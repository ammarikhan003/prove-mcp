"""Turn validated Filter/SortSpec models into parameterized SQL fragments.

Values are always bound as $-placeholders and appended to `params` --
never interpolated into the SQL string. Column names are only accepted
after `introspection.resolve_column_name` has matched them against the
live schema cache; this module then quotes them (identifiers.quote_ident)
before use. Together this is design decision 4A in DESIGN.md.
"""

from __future__ import annotations

from typing import Any

from .errors import ToolError
from .identifiers import quote_ident
from .models import Filter, TableDetail
from .introspection import resolve_column_name

_SIMPLE_OPS = {"=": "=", "!=": "!=", ">": ">", ">=": ">=", "<": "<", "<=": "<="}


def build_filter_predicate(detail: TableDetail, f: Filter, params: list[Any]) -> str:
    col = resolve_column_name(detail, f.column)
    quoted = quote_ident(col.name)

    if f.op == "is_null":
        return f"{quoted} IS NULL"
    if f.op == "is_not_null":
        return f"{quoted} IS NOT NULL"

    if f.op == "in":
        if not isinstance(f.value, list) or len(f.value) == 0:
            raise ToolError("INVALID_FILTER", f"Filter on '{f.column}' with op 'in' requires a non-empty list value.")
        params.append(list(f.value))
        return f"{quoted} = ANY(${len(params)})"

    if f.value is None:
        raise ToolError("INVALID_FILTER", f"Filter on '{f.column}' with op '{f.op}' requires a value.")

    if f.op == "like":
        params.append(f.value)
        return f"{quoted} LIKE ${len(params)}"

    if f.op == "ilike":
        params.append(f.value)
        return f"{quoted} ILIKE ${len(params)}"

    if f.op in _SIMPLE_OPS:
        params.append(f.value)
        return f"{quoted} {_SIMPLE_OPS[f.op]} ${len(params)}"

    raise ToolError("INVALID_FILTER", f"Unsupported filter operator '{f.op}'.")


def build_where_clause(detail: TableDetail, filters: list[Filter] | None, params: list[Any]) -> str:
    """Return the ANDed predicate text (no leading WHERE, "" if no filters)
    so callers can combine it with other predicates (join anchors, cursor
    predicates) before deciding whether/where to add the WHERE keyword."""
    if not filters:
        return ""
    predicates = [build_filter_predicate(detail, f, params) for f in filters]
    return " AND ".join(predicates)
