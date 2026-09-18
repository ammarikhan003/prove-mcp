"""Live schema introspection against pg_catalog, cached with a TTL.

Everything here reads pg_catalog/information_schema directly (never
search_path-dependent regclass casts) so it's robust regardless of the
agent role's search_path. This is also the *source of truth* allowlist
that identifiers.py's quoting relies on: a table/column name is only ever
put into SQL text after being matched against what these queries returned,
not against the raw string the agent sent.
"""

from __future__ import annotations

import difflib
import time
from dataclasses import dataclass

import asyncpg

from .errors import ToolError
from .models import ColumnInfo, RelationshipInfo, TableDetail, TableInfo

_LIST_TABLES_SQL = """
    select n.nspname as schema_name,
           c.relname as table_name,
           case c.relkind when 'r' then 'table' when 'p' then 'table' else 'view' end as kind,
           obj_description(c.oid, 'pg_class') as description,
           greatest(c.reltuples, 0)::bigint as approx_row_count
    from pg_class c
    join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = any($1::text[])
      and c.relkind in ('r', 'p', 'v', 'm')
      and c.relname not like 'pg_%'
    order by n.nspname, c.relname
"""

_PRIMARY_KEY_SQL = """
    select a.attname as column_name
    from pg_index i
    join pg_class c on c.oid = i.indrelid
    join pg_namespace n on n.oid = c.relnamespace
    join pg_attribute a on a.attrelid = c.oid and a.attnum = any(i.indkey::int2[])
    where i.indisprimary
      and n.nspname = $1 and c.relname = $2
    order by array_position(i.indkey::int2[], a.attnum)
"""

_COLUMNS_SQL = """
    select a.attname as column_name,
           format_type(a.atttypid, a.atttypmod) as data_type,
           not a.attnotnull as nullable,
           col_description(a.attrelid, a.attnum) as description
    from pg_attribute a
    join pg_class c on c.oid = a.attrelid
    join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = $1 and c.relname = $2
      and a.attnum > 0 and not a.attisdropped
    order by a.attnum
"""

# Foreign keys defined *on* (schema, table) -- i.e. this table holds the FK
# column(s) and references some other table (many_to_one from here).
_FK_FROM_SQL = """
    select con.conname,
           a.attname as local_column,
           fn.nspname as ref_schema,
           fc.relname as ref_table,
           fa.attname as ref_column,
           ck.ord
    from pg_constraint con
    join pg_class c on c.oid = con.conrelid
    join pg_namespace n on n.oid = c.relnamespace
    join pg_class fc on fc.oid = con.confrelid
    join pg_namespace fn on fn.oid = fc.relnamespace
    join unnest(con.conkey) with ordinality as ck(attnum, ord) on true
    join unnest(con.confkey) with ordinality as fk(attnum, ord) on fk.ord = ck.ord
    join pg_attribute a on a.attrelid = con.conrelid and a.attnum = ck.attnum
    join pg_attribute fa on fa.attrelid = con.confrelid and fa.attnum = fk.attnum
    where con.contype = 'f' and n.nspname = $1 and c.relname = $2
    order by con.conname, ck.ord
"""

# Foreign keys defined on *other* tables that reference (schema, table) --
# i.e. this table is the parent (one_to_many from here).
_FK_TO_SQL = """
    select con.conname,
           n.nspname as child_schema,
           c.relname as child_table,
           a.attname as local_column,
           fa.attname as ref_column,
           ck.ord
    from pg_constraint con
    join pg_class c on c.oid = con.conrelid
    join pg_namespace n on n.oid = c.relnamespace
    join pg_class fc on fc.oid = con.confrelid
    join pg_namespace fn on fn.oid = fc.relnamespace
    join unnest(con.conkey) with ordinality as ck(attnum, ord) on true
    join unnest(con.confkey) with ordinality as fk(attnum, ord) on fk.ord = ck.ord
    join pg_attribute a on a.attrelid = con.conrelid and a.attnum = ck.attnum
    join pg_attribute fa on fa.attrelid = con.confrelid and fa.attnum = fk.attnum
    where con.contype = 'f' and fn.nspname = $1 and fc.relname = $2
    order by con.conname, ck.ord
"""


def _group_fk_rows(rows: list[asyncpg.Record], key_prefix: str) -> dict[str, dict]:
    grouped: dict[str, dict] = {}
    for r in rows:
        conname = r["conname"]
        grouped.setdefault(conname, {"local": [], "ref": []})
        grouped[conname]["local"].append(r["local_column"])
        grouped[conname]["ref"].append(r["ref_column"])
    return grouped


async def _fetch_relationships(conn: asyncpg.Connection, schema: str, table: str) -> tuple[RelationshipInfo, ...]:
    rels: list[RelationshipInfo] = []

    from_rows = await conn.fetch(_FK_FROM_SQL, schema, table)
    for conname, cols in _group_fk_rows(from_rows, "from").items():
        sample = next(r for r in from_rows if r["conname"] == conname)
        rels.append(
            RelationshipInfo(
                name=conname,
                type="many_to_one",
                local_columns=tuple(cols["local"]),
                referenced_columns=tuple(cols["ref"]),
                target_schema=sample["ref_schema"],
                target_table=sample["ref_table"],
            )
        )

    to_rows = await conn.fetch(_FK_TO_SQL, schema, table)
    for conname, cols in _group_fk_rows(to_rows, "to").items():
        sample = next(r for r in to_rows if r["conname"] == conname)
        # From this (parent) table's point of view: local_columns are the
        # columns on *this* table being referenced; referenced_columns are
        # the FK columns on the child table that point back at them.
        rels.append(
            RelationshipInfo(
                name=conname,
                type="one_to_many",
                local_columns=tuple(cols["ref"]),
                referenced_columns=tuple(cols["local"]),
                target_schema=sample["child_schema"],
                target_table=sample["child_table"],
            )
        )

    return tuple(rels)


async def describe_table_live(conn: asyncpg.Connection, schema: str, table: str) -> TableDetail:
    pk_rows = await conn.fetch(_PRIMARY_KEY_SQL, schema, table)
    primary_key = tuple(r["column_name"] for r in pk_rows)

    col_rows = await conn.fetch(_COLUMNS_SQL, schema, table)
    fk_from_rows = await conn.fetch(_FK_FROM_SQL, schema, table)
    fk_local_columns = {r["local_column"] for r in fk_from_rows}

    columns = tuple(
        ColumnInfo(
            name=r["column_name"],
            data_type=r["data_type"],
            nullable=r["nullable"],
            is_primary_key=r["column_name"] in primary_key,
            is_foreign_key=r["column_name"] in fk_local_columns,
            description=r["description"],
        )
        for r in col_rows
    )

    relationships = await _fetch_relationships(conn, schema, table)

    tbl_row = await conn.fetchrow(
        """
        select case c.relkind when 'r' then 'table' when 'p' then 'table' else 'view' end as kind,
               obj_description(c.oid, 'pg_class') as description
        from pg_class c join pg_namespace n on n.oid = c.relnamespace
        where n.nspname = $1 and c.relname = $2
        """,
        schema,
        table,
    )

    return TableDetail(
        schema_name=schema,
        table_name=table,
        kind=tbl_row["kind"] if tbl_row else "table",
        description=tbl_row["description"] if tbl_row else None,
        primary_key=primary_key,
        columns=columns,
        relationships=relationships,
    )


@dataclass
class SchemaCache:
    """In-memory, TTL-refreshed snapshot of the allowed schemas.

    This *is* the allowlist -- resolve_table/resolve_columns reject
    anything not present here before any SQL referencing it is built.
    """

    pool: asyncpg.Pool
    allowed_schemas: list[str]
    ttl_seconds: int

    _tables: dict[str, TableInfo] | None = None
    _details: dict[str, TableDetail] = None  # type: ignore[assignment]
    _loaded_at: float = 0.0

    def __post_init__(self) -> None:
        self._details = {}

    def _fresh(self) -> bool:
        return self._tables is not None and (time.monotonic() - self._loaded_at) < self.ttl_seconds

    async def refresh(self) -> None:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(_LIST_TABLES_SQL, self.allowed_schemas)
        tables: dict[str, TableInfo] = {}
        for r in rows:
            qualified = f"{r['schema_name']}.{r['table_name']}"
            tables[qualified] = TableInfo(
                schema_name=r["schema_name"],
                table_name=r["table_name"],
                kind=r["kind"],
                description=r["description"],
                approx_row_count=r["approx_row_count"],
                primary_key=None,  # filled in lazily by describe_table (cheap to skip here)
            )
        self._tables = tables
        self._details = {}
        self._loaded_at = time.monotonic()

    async def _ensure_fresh(self) -> None:
        if not self._fresh():
            await self.refresh()

    async def list_tables(self, name_contains: str | None = None) -> list[TableInfo]:
        await self._ensure_fresh()
        assert self._tables is not None
        values = list(self._tables.values())
        if name_contains:
            needle = name_contains.lower()
            values = [t for t in values if needle in t.table_name.lower()]
        # Backfill primary_key (and provenance_note) via describe_table so
        # list_tables can flag provenance-limited tables without a second
        # network round trip per caller.
        result = []
        for t in values:
            detail = await self.get_detail(f"{t.schema_name}.{t.table_name}")
            pk = detail.primary_key if detail.primary_key else None
            result.append(
                TableInfo(
                    schema_name=t.schema_name,
                    table_name=t.table_name,
                    kind=t.kind,
                    description=t.description,
                    approx_row_count=t.approx_row_count,
                    primary_key=pk,
                )
            )
        return result

    async def get_detail(self, qualified_name: str) -> TableDetail:
        await self._ensure_fresh()
        assert self._tables is not None
        if qualified_name in self._details:
            return self._details[qualified_name]
        if qualified_name not in self._tables:
            raise self._not_found_error(qualified_name)
        schema, table = qualified_name.split(".", 1)
        async with self.pool.acquire() as conn:
            detail = await describe_table_live(conn, schema, table)
        self._details[qualified_name] = detail
        return detail

    async def resolve_table(self, table_ref: str) -> TableDetail:
        """Resolve a caller-supplied table reference to a validated TableDetail.

        Accepts "schema.table" or a bare "table" name, in which case each
        allowed schema is tried in order. Never treats the caller's string
        as SQL -- it's only ever used as a dict key against introspected
        results.
        """
        await self._ensure_fresh()
        assert self._tables is not None

        if "." in table_ref:
            schema, _, name = table_ref.partition(".")
            qualified = f"{schema}.{name}"
            if schema not in self.allowed_schemas:
                raise ToolError(
                    "TABLE_NOT_ALLOWED",
                    f"Schema '{schema}' is not in the allowed set: {', '.join(self.allowed_schemas)}",
                )
            if qualified not in self._tables:
                raise self._not_found_error(qualified)
            return await self.get_detail(qualified)

        candidates = [f"{s}.{table_ref}" for s in self.allowed_schemas if f"{s}.{table_ref}" in self._tables]
        if not candidates:
            raise self._not_found_error(table_ref)
        if len(candidates) > 1:
            raise ToolError(
                "TABLE_NOT_FOUND",
                f"'{table_ref}' is ambiguous across schemas: {', '.join(candidates)}. "
                "Use a schema-qualified name.",
            )
        return await self.get_detail(candidates[0])

    def _not_found_error(self, table_ref: str) -> ToolError:
        assert self._tables is not None
        names = list(self._tables.keys())
        close = difflib.get_close_matches(table_ref, names, n=1)
        hint = f"did you mean '{close[0]}'?" if close else None
        return ToolError("TABLE_NOT_FOUND", f"No table '{table_ref}' in the allowed schemas.", hint)


def resolve_columns(detail: TableDetail, requested: list[str] | None) -> list[ColumnInfo]:
    """Validate requested column names against a table's real columns.

    Unknown column -> COLUMN_NOT_FOUND with a fuzzy-match hint (design
    decision 6A in DESIGN.md).
    """
    if requested is None:
        return list(detail.columns)
    by_name = {c.name: c for c in detail.columns}
    result = []
    all_names = list(by_name.keys())
    for name in requested:
        col = by_name.get(name)
        if col is None:
            close = difflib.get_close_matches(name, all_names, n=1)
            hint = f"did you mean '{close[0]}'?" if close else None
            raise ToolError(
                "COLUMN_NOT_FOUND",
                f"Column '{name}' does not exist on {detail.qualified_name}.",
                hint,
            )
        result.append(col)
    return result


def resolve_column_name(detail: TableDetail, name: str) -> ColumnInfo:
    return resolve_columns(detail, [name])[0]
