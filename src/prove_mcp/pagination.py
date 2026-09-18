"""Keyset (cursor) pagination -- not OFFSET.

OFFSET pagination drifts under concurrent writes (row N shifts as rows are
inserted/deleted ahead of it) and gets slower the deeper you page. Keyset
pagination compares against the last row's own sort-column values, so it's
stable and constant-time regardless of page depth.

To keep pagination correct under an arbitrary caller-supplied sort
(possibly with mixed asc/desc directions across columns), the WHERE clause
is a standard "row value" OR-chain rather than a single tuple comparison
(tuple comparison only works when every column shares one direction).
Primary key columns are always appended as a final tiebreaker so ordering
is deterministic even when the caller's sort has duplicate values.

Known v1 limitation: NULLs in a sort column are not given special
ordering treatment in the keyset predicate (no NULLS FIRST/LAST handling).
Sorting on a nullable column with a mix of NULL and non-NULL values may
skip or repeat rows at the boundary. Fine for PK-based default sort
(primary keys are NOT NULL); worth tightening if arbitrary nullable sort
columns turn out to matter in practice.
"""

from __future__ import annotations

import base64
import datetime
import decimal
import json
import uuid
from typing import Any

from .errors import ToolError
from .identifiers import quote_ident
from .models import SortSpec, TableDetail


def effective_sort(detail: TableDetail, sort: list[SortSpec] | None) -> list[SortSpec]:
    """Caller's requested sort, plus primary-key columns appended as a
    tiebreaker (skipped if already present) so ordering is deterministic
    and a keyset cursor is always well-defined."""
    result = list(sort or [])
    have = {s.column for s in result}
    for pk_col in detail.primary_key:
        if pk_col not in have:
            result.append(SortSpec(column=pk_col, direction="asc"))
    return result


def build_order_by(sort: list[SortSpec]) -> str:
    parts = [f"{quote_ident(s.column)} {'ASC' if s.direction == 'asc' else 'DESC'}" for s in sort]
    return " ORDER BY " + ", ".join(parts)


def _encode_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return {"t": "raw", "v": value}
    if isinstance(value, datetime.datetime):
        return {"t": "datetime", "v": value.isoformat()}
    if isinstance(value, datetime.date):
        return {"t": "date", "v": value.isoformat()}
    if isinstance(value, decimal.Decimal):
        return {"t": "decimal", "v": str(value)}
    if isinstance(value, uuid.UUID):
        return {"t": "uuid", "v": str(value)}
    # Fall back to string form; comparisons against this cursor value will
    # be done as text, which is only correct for text-like columns. This
    # keeps pagination from crashing on an unanticipated type rather than
    # silently mis-sorting a common one.
    return {"t": "str", "v": str(value)}


def _decode_value(encoded: dict[str, Any]) -> Any:
    t, v = encoded["t"], encoded["v"]
    if t == "raw":
        return v
    if t == "datetime":
        return datetime.datetime.fromisoformat(v)
    if t == "date":
        return datetime.date.fromisoformat(v)
    if t == "decimal":
        return decimal.Decimal(v)
    if t == "uuid":
        return uuid.UUID(v)
    if t == "str":
        return v
    raise ToolError("INVALID_CURSOR", f"Cursor contains an unrecognized value type '{t}'.")


def encode_cursor(sort: list[SortSpec], row_values: list[Any]) -> str:
    payload = {
        "cols": [s.column for s in sort],
        "dirs": [s.direction for s in sort],
        "vals": [_encode_value(v) for v in row_values],
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_cursor(cursor: str, expected_sort: list[SortSpec]) -> list[Any]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        payload = json.loads(raw)
        cols = payload["cols"]
        dirs = payload["dirs"]
        vals = payload["vals"]
    except Exception as exc:  # noqa: BLE001 - any malformed cursor maps to one error
        raise ToolError("INVALID_CURSOR", "Cursor is malformed or corrupted.") from exc

    expected_cols = [s.column for s in expected_sort]
    expected_dirs = [s.direction for s in expected_sort]
    if cols != expected_cols or dirs != expected_dirs:
        raise ToolError(
            "INVALID_CURSOR",
            "Cursor was issued for a different sort order than this request. "
            "Pass the same 'sort' value used on the call that returned this cursor.",
        )
    return [_decode_value(v) for v in vals]


def build_keyset_predicate(sort: list[SortSpec], cursor_values: list[Any], params: list[Any]) -> str:
    """Row-value OR-chain: strictly-after the cursor row in `sort` order,
    honoring each column's own direction independently."""
    clauses = []
    for i in range(len(sort)):
        equalities = []
        for j in range(i):
            params.append(cursor_values[j])
            equalities.append(f"{quote_ident(sort[j].column)} = ${len(params)}")
        op = ">" if sort[i].direction == "asc" else "<"
        params.append(cursor_values[i])
        equalities.append(f"{quote_ident(sort[i].column)} {op} ${len(params)}")
        clauses.append("(" + " AND ".join(equalities) + ")")
    return "(" + " OR ".join(clauses) + ")"
