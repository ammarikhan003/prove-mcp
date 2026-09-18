"""Tool logic: everything a tool call actually does, independent of the
MCP transport. server.py's @mcp.tool() functions are thin wrappers around
these -- catch ToolError, run to_jsonable, return a dict.

Kept as plain async functions (not classes) operating on an AppState,
mirroring the tool surface in DESIGN.md one function per tool, plus a
shared `fetch_page` used by both query_rows and query_related.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import asyncpg

from . import audit, pagination
from .errors import ToolError
from .filters import build_where_clause
from .identifiers import quote_ident, quote_qualified
from .introspection import resolve_column_name, resolve_columns
from .models import AggregateSpec, ColumnInfo, Filter, SortSpec, TableDetail
from .state import AppState

_AGG_FN_SQL = {"count": "count", "sum": "sum", "avg": "avg", "min": "min", "max": "max"}


def _require_primary_key(detail: TableDetail) -> None:
    if not detail.primary_key:
        raise ToolError(
            "TABLE_NOT_ALLOWED",
            f"{detail.qualified_name} has no primary key. Row-level provenance is "
            "unavailable for this table, so it can't be queried by row-oriented tools.",
        )


def _clamp_limit(requested: int | None, cfg) -> int:
    if requested is not None and requested <= 0:
        raise ToolError("LIMIT_EXCEEDED", "'limit' must be a positive integer.")
    base = requested if requested is not None else cfg.default_page_size
    return min(base, cfg.max_page_size)


async def _run_query(pool: asyncpg.Pool, sql: str, params: list[Any]) -> list[asyncpg.Record]:
    try:
        return await pool.fetch(sql, *params)
    except asyncpg.exceptions.QueryCanceledError as exc:
        raise ToolError("QUERY_TIMEOUT", "The query exceeded the server's statement timeout.") from exc
    except asyncpg.PostgresError as exc:
        raise ToolError("QUERY_FAILED", "The database rejected this query.") from exc


def _columns_provenance(source_table: str, columns: list[ColumnInfo]) -> list[dict]:
    return [
        {"name": c.name, "source_table": source_table, "source_column": c.name, "data_type": c.data_type}
        for c in columns
    ]


def _row_dict(record: asyncpg.Record, output_columns: list[ColumnInfo], detail: TableDetail, via: dict | None) -> dict:
    row: dict[str, Any] = {
        "values": {c.name: record[c.name] for c in output_columns},
        "row_ref": {"table": detail.qualified_name, "primary_key": {pk: record[pk] for pk in detail.primary_key}},
    }
    if via is not None:
        row["via"] = via
    return row


def _row_bytes(row: dict) -> int:
    # Cheap size estimate; exactness doesn't matter, just needs to be a
    # stable, monotonic proxy for "how much this row costs to return."
    return len(repr(row))


@dataclass
class PageResult:
    source_table: str
    output_columns: list[ColumnInfo]
    rows: list[dict]
    truncated: bool
    next_cursor: str | None
    fetched_at: datetime
    eff_sort: list[SortSpec] = field(default_factory=list)
    limit_applied: int = 0

    def to_public_dict(self, query_id: str) -> dict:
        return {
            "table": self.source_table,
            "columns": _columns_provenance(self.source_table, self.output_columns),
            "rows": self.rows,
            "next_cursor": self.next_cursor,
            "truncated": self.truncated,
            "fetched_at": self.fetched_at.isoformat(),
            "query_id": query_id,
        }


async def fetch_page(
    state: AppState,
    detail: TableDetail,
    *,
    output_columns: list[ColumnInfo],
    filters: list[Filter] | None,
    sort: list[SortSpec] | None,
    cursor: str | None,
    limit: int | None,
    extra_predicate: str | None = None,
    extra_params: list[Any] | None = None,
    source_table_for_provenance: str | None = None,
    via: dict | None = None,
) -> PageResult:
    _require_primary_key(detail)
    cfg = state.config
    eff_sort = pagination.effective_sort(detail, sort)
    for s in eff_sort:
        resolve_column_name(detail, s.column)

    select_names = list(
        dict.fromkeys([c.name for c in output_columns] + list(detail.primary_key) + [s.column for s in eff_sort])
    )
    limit_applied = _clamp_limit(limit, cfg)

    params: list[Any] = list(extra_params or [])
    predicates: list[str] = []
    if extra_predicate:
        predicates.append(extra_predicate)
    filter_predicate = build_where_clause(detail, filters, params)
    if filter_predicate:
        predicates.append(filter_predicate)
    if cursor:
        cursor_values = pagination.decode_cursor(cursor, eff_sort)
        predicates.append(pagination.build_keyset_predicate(eff_sort, cursor_values, params))

    where_sql = " WHERE " + " AND ".join(predicates) if predicates else ""
    order_sql = pagination.build_order_by(eff_sort)
    select_sql = ", ".join(quote_ident(n) for n in select_names)
    table_sql = quote_qualified(detail.schema_name, detail.table_name)

    sql = f"SELECT {select_sql} FROM {table_sql}{where_sql}{order_sql} LIMIT {limit_applied + 1}"
    records = await _run_query(state.agent_pool, sql, params)

    has_more = len(records) > limit_applied
    page = records[:limit_applied]

    source_table = source_table_for_provenance or detail.qualified_name
    included: list[dict] = []
    running_bytes = 64
    truncated_by_budget = False
    for record in page:
        row = _row_dict(record, output_columns, detail, via)
        size = _row_bytes(row)
        if included and running_bytes + size > cfg.max_response_bytes:
            truncated_by_budget = True
            break
        included.append(row)
        running_bytes += size

    truncated = has_more or truncated_by_budget
    next_cursor = None
    if truncated and included:
        last_included_record = page[len(included) - 1]
        cursor_vals = [last_included_record[s.column] for s in eff_sort]
        next_cursor = pagination.encode_cursor(eff_sort, cursor_vals)

    return PageResult(
        source_table=source_table,
        output_columns=output_columns,
        rows=included,
        truncated=truncated,
        next_cursor=next_cursor,
        fetched_at=audit.now_utc(),
        eff_sort=eff_sort,
        limit_applied=limit_applied,
    )


# --------------------------------------------------------------------- #
# list_tables / describe_table
# --------------------------------------------------------------------- #


async def list_tables(state: AppState, schema_filter: str | None, name_contains: str | None) -> dict:
    tables = await state.schema_cache.list_tables(name_contains=name_contains)
    if schema_filter:
        tables = [t for t in tables if t.schema_name == schema_filter]

    result = []
    for t in tables:
        entry: dict[str, Any] = {
            "table": f"{t.schema_name}.{t.table_name}",
            "kind": t.kind,
            "description": t.description,
            "approx_row_count": t.approx_row_count,
            "primary_key": list(t.primary_key) if t.primary_key else None,
        }
        if not t.primary_key:
            entry["provenance_note"] = (
                "No primary key defined; row-level provenance is unavailable, "
                "so this table cannot be queried by get_row/query_rows/query_related."
            )
        result.append(entry)
    return {"tables": result}


async def describe_table(state: AppState, table: str) -> dict:
    detail = await state.schema_cache.resolve_table(table)
    columns = [
        {
            "name": c.name,
            "data_type": c.data_type,
            "nullable": c.nullable,
            "is_primary_key": c.is_primary_key,
            "is_foreign_key": c.is_foreign_key,
            "description": c.description,
        }
        for c in detail.columns
    ]
    relationships = [
        {
            "name": r.name,
            "type": r.type,
            "via_column": list(r.local_columns) if len(r.local_columns) > 1 else r.local_columns[0],
            "target_table": f"{r.target_schema}.{r.target_table}",
            "target_column": list(r.referenced_columns) if len(r.referenced_columns) > 1 else r.referenced_columns[0],
        }
        for r in detail.relationships
    ]
    return {
        "table": detail.qualified_name,
        "columns": columns,
        "primary_key": list(detail.primary_key),
        "relationships": relationships,
    }


# --------------------------------------------------------------------- #
# count_rows / get_row
# --------------------------------------------------------------------- #


async def count_rows(state: AppState, table: str, filters: list[Filter] | None) -> dict:
    detail = await state.schema_cache.resolve_table(table)
    params: list[Any] = []
    predicate = build_where_clause(detail, filters, params)
    where_sql = f" WHERE {predicate}" if predicate else ""
    table_sql = quote_qualified(detail.schema_name, detail.table_name)
    sql = f"SELECT count(*) AS c FROM {table_sql}{where_sql}"
    records = await _run_query(state.agent_pool, sql, params)
    return {
        "table": detail.qualified_name,
        "filters_applied": [f.model_dump() for f in (filters or [])],
        "count": records[0]["c"],
        "as_of": audit.now_utc().isoformat(),
    }


async def get_row(state: AppState, table: str, primary_key: dict[str, Any], columns: list[str] | None) -> dict:
    detail = await state.schema_cache.resolve_table(table)
    _require_primary_key(detail)
    if set(primary_key.keys()) != set(detail.primary_key):
        raise ToolError(
            "INVALID_FILTER",
            f"primary_key must provide exactly these columns: {list(detail.primary_key)}",
        )
    output_columns = resolve_columns(detail, columns)

    params: list[Any] = []
    predicates = []
    for pk in detail.primary_key:
        params.append(primary_key[pk])
        predicates.append(f"{quote_ident(pk)} = ${len(params)}")
    select_names = list(dict.fromkeys([c.name for c in output_columns] + list(detail.primary_key)))
    select_sql = ", ".join(quote_ident(n) for n in select_names)
    table_sql = quote_qualified(detail.schema_name, detail.table_name)
    sql = f"SELECT {select_sql} FROM {table_sql} WHERE {' AND '.join(predicates)} LIMIT 1"
    records = await _run_query(state.agent_pool, sql, params)
    if not records:
        raise ToolError("ROW_NOT_FOUND", f"No row in {detail.qualified_name} with primary key {primary_key}.")
    record = records[0]

    return {
        "table": detail.qualified_name,
        "row": {c.name: record[c.name] for c in output_columns},
        "row_ref": {"table": detail.qualified_name, "primary_key": {pk: record[pk] for pk in detail.primary_key}},
        "columns": _columns_provenance(detail.qualified_name, output_columns),
        "fetched_at": audit.now_utc().isoformat(),
    }


# --------------------------------------------------------------------- #
# query_rows
# --------------------------------------------------------------------- #


async def query_rows(
    state: AppState,
    table: str,
    columns: list[str] | None,
    filters: list[Filter] | None,
    sort: list[SortSpec] | None,
    limit: int | None,
    cursor: str | None,
) -> dict:
    detail = await state.schema_cache.resolve_table(table)
    output_columns = resolve_columns(detail, columns)
    page = await fetch_page(
        state, detail, output_columns=output_columns, filters=filters, sort=sort, cursor=cursor, limit=limit
    )
    query_id = await audit.record_query(
        state.audit_pool,
        tool_name="query_rows",
        tables=[detail.qualified_name],
        filters=[f.model_dump() for f in (filters or [])],
        sort=[s.model_dump() for s in page.eff_sort],
        columns=[c.name for c in output_columns],
        row_limit=page.limit_applied,
        row_count_returned=len(page.rows),
        contributing_row_count=None,
        as_of=page.fetched_at,
    )
    return page.to_public_dict(query_id)


# --------------------------------------------------------------------- #
# query_related
# --------------------------------------------------------------------- #


async def query_related(
    state: AppState,
    from_table: str,
    from_primary_key: dict[str, Any],
    relationship: str,
    filters: list[Filter] | None,
    sort: list[SortSpec] | None,
    limit: int | None,
    cursor: str | None,
) -> dict:
    from_detail = await state.schema_cache.resolve_table(from_table)
    _require_primary_key(from_detail)
    if set(from_primary_key.keys()) != set(from_detail.primary_key):
        raise ToolError(
            "INVALID_FILTER",
            f"from_primary_key must provide exactly these columns: {list(from_detail.primary_key)}",
        )

    rel = from_detail.relationship(relationship)
    if rel is None:
        names = [r.name for r in from_detail.relationships]
        close = difflib.get_close_matches(relationship, names, n=1)
        hint = f"did you mean '{close[0]}'? Call describe_table to list relationships." if close else (
            "Call describe_table to list this table's relationships."
        )
        raise ToolError(
            "RELATIONSHIP_NOT_FOUND", f"No relationship '{relationship}' on {from_detail.qualified_name}.", hint
        )

    target_detail = await state.schema_cache.resolve_table(f"{rel.target_schema}.{rel.target_table}")
    _require_primary_key(target_detail)

    # Fetch just enough of the anchor row to resolve this relationship hop:
    # its own primary key (to find it) plus whichever local_columns the
    # relationship needs (which may differ from the primary key, e.g. a FK
    # referencing a non-PK unique column).
    anchor_select = list(dict.fromkeys(list(rel.local_columns) + list(from_detail.primary_key)))
    anchor_params: list[Any] = []
    anchor_predicates = []
    for pk in from_detail.primary_key:
        anchor_params.append(from_primary_key[pk])
        anchor_predicates.append(f"{quote_ident(pk)} = ${len(anchor_params)}")
    anchor_select_sql = ", ".join(quote_ident(n) for n in anchor_select)
    anchor_table_sql = quote_qualified(from_detail.schema_name, from_detail.table_name)
    anchor_sql = (
        f"SELECT {anchor_select_sql} FROM {anchor_table_sql} "
        f"WHERE {' AND '.join(anchor_predicates)} LIMIT 1"
    )
    anchor_records = await _run_query(state.agent_pool, anchor_sql, anchor_params)
    if not anchor_records:
        raise ToolError(
            "ROW_NOT_FOUND", f"No row in {from_detail.qualified_name} with primary key {from_primary_key}."
        )
    anchor = anchor_records[0]
    anchor_values = [anchor[c] for c in rel.local_columns]

    extra_params = list(anchor_values)
    extra_predicate = " AND ".join(
        f"{quote_ident(col)} = ${i + 1}" for i, col in enumerate(rel.referenced_columns)
    )

    output_columns = list(target_detail.columns)
    via = {"from_table": from_detail.qualified_name, "from_primary_key": from_primary_key, "relationship": relationship}

    page = await fetch_page(
        state,
        target_detail,
        output_columns=output_columns,
        filters=filters,
        sort=sort,
        cursor=cursor,
        limit=limit,
        extra_predicate=extra_predicate,
        extra_params=extra_params,
        via=via,
    )
    query_id = await audit.record_query(
        state.audit_pool,
        tool_name="query_related",
        tables=[from_detail.qualified_name, target_detail.qualified_name],
        filters=[f.model_dump() for f in (filters or [])],
        sort=[s.model_dump() for s in page.eff_sort],
        columns=[c.name for c in output_columns],
        row_limit=page.limit_applied,
        row_count_returned=len(page.rows),
        contributing_row_count=None,
        as_of=page.fetched_at,
    )
    return page.to_public_dict(query_id)


# --------------------------------------------------------------------- #
# aggregate_rows
# --------------------------------------------------------------------- #


async def aggregate_rows(
    state: AppState,
    table: str,
    group_by: list[str] | None,
    aggregates: list[AggregateSpec],
    filters: list[Filter] | None,
    sort: list[SortSpec] | None,
    limit: int | None,
) -> dict:
    detail = await state.schema_cache.resolve_table(table)
    if not aggregates:
        raise ToolError("INVALID_FILTER", "aggregate_rows requires at least one entry in 'aggregates'.")

    group_cols = resolve_columns(detail, group_by) if group_by else []

    alias_seen: set[str] = set()
    select_aggs: list[tuple[AggregateSpec, str]] = []
    for spec in aggregates:
        if spec.alias in alias_seen:
            raise ToolError("INVALID_FILTER", f"Duplicate aggregate alias '{spec.alias}'.")
        alias_seen.add(spec.alias)
        if spec.fn == "count" and spec.column is None:
            expr = "count(*)"
        else:
            if spec.column is None:
                raise ToolError("INVALID_FILTER", f"Aggregate '{spec.alias}' (fn='{spec.fn}') requires a column.")
            col = resolve_column_name(detail, spec.column)
            expr = f"{_AGG_FN_SQL[spec.fn]}({quote_ident(col.name)})"
        select_aggs.append((spec, expr))

    params: list[Any] = []
    predicate = build_where_clause(detail, filters, params)
    where_sql = f" WHERE {predicate}" if predicate else ""
    group_sql = " GROUP BY " + ", ".join(quote_ident(c.name) for c in group_cols) if group_cols else ""

    select_parts = [quote_ident(c.name) for c in group_cols]
    select_parts += [f"{expr} AS {quote_ident(spec.alias)}" for spec, expr in select_aggs]
    select_parts.append("count(*) AS __contrib_count")
    select_sql = ", ".join(select_parts)

    valid_sort_names = {c.name for c in group_cols} | {spec.alias for spec, _ in select_aggs}
    order_sql = ""
    if sort:
        parts = []
        for s in sort:
            if s.column not in valid_sort_names:
                raise ToolError(
                    "COLUMN_NOT_FOUND",
                    f"Cannot sort by '{s.column}': not a group-by column or aggregate alias.",
                )
            parts.append(f"{quote_ident(s.column)} {'ASC' if s.direction == 'asc' else 'DESC'}")
        order_sql = " ORDER BY " + ", ".join(parts)

    limit_applied = _clamp_limit(limit, state.config)
    table_sql = quote_qualified(detail.schema_name, detail.table_name)
    sql = f"SELECT {select_sql} FROM {table_sql}{where_sql}{group_sql}{order_sql} LIMIT {limit_applied}"
    records = await _run_query(state.agent_pool, sql, params)

    rows = []
    for record in records:
        group = {c.name: record[c.name] for c in group_cols}
        contrib = record["__contrib_count"]
        aggs = {
            spec.alias: {
                "value": record[spec.alias],
                "fn": spec.fn,
                "over_column": spec.column,
                "contributing_row_count": contrib,
            }
            for spec, _ in select_aggs
        }
        rows.append({"group": group, "aggregates": aggs})

    as_of = audit.now_utc()
    query_id = await audit.record_query(
        state.audit_pool,
        tool_name="aggregate_rows",
        tables=[detail.qualified_name],
        filters=[f.model_dump() for f in (filters or [])],
        sort=[s.model_dump() for s in (sort or [])],
        columns=[c.name for c in group_cols] + [spec.alias for spec, _ in select_aggs],
        row_limit=limit_applied,
        row_count_returned=len(rows),
        contributing_row_count=None,
        as_of=as_of,
    )

    return {
        "rows": rows,
        "provenance": {
            "query_id": query_id,
            "filters_applied": [f.model_dump() for f in (filters or [])],
            "as_of": as_of.isoformat(),
            "row_limit_applied": limit_applied,
        },
    }


# --------------------------------------------------------------------- #
# get_provenance
# --------------------------------------------------------------------- #


async def get_provenance(state: AppState, query_id: str) -> dict:
    record = await audit.fetch_query(state.audit_pool, query_id)
    if record is None:
        raise ToolError(
            "ROW_NOT_FOUND",
            f"No audit record for query_id '{query_id}'.",
            f"It may be older than the {state.config.audit_retention_days}-day retention window, "
            "or the id may be wrong.",
        )
    return record
