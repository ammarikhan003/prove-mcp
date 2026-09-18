import datetime
import decimal
import uuid

import pytest

from prove_mcp.errors import ToolError
from prove_mcp.models import SortSpec
from prove_mcp.pagination import (
    build_keyset_predicate,
    build_order_by,
    decode_cursor,
    effective_sort,
    encode_cursor,
)


def test_effective_sort_appends_pk_tiebreaker(orders_table):
    sort = effective_sort(orders_table, [SortSpec(column="created_at", direction="desc")])
    assert [s.column for s in sort] == ["created_at", "id"]
    assert sort[1].direction == "asc"


def test_effective_sort_skips_pk_already_present(orders_table):
    sort = effective_sort(orders_table, [SortSpec(column="id", direction="desc")])
    assert [s.column for s in sort] == ["id"]


def test_effective_sort_defaults_to_pk_when_no_sort_given(orders_table):
    sort = effective_sort(orders_table, None)
    assert [s.column for s in sort] == ["id"]


def test_build_order_by():
    sort = [SortSpec(column="created_at", direction="desc"), SortSpec(column="id", direction="asc")]
    assert build_order_by(sort) == ' ORDER BY "created_at" DESC, "id" ASC'


@pytest.mark.parametrize(
    "value",
    [
        1,
        "hello",
        True,
        None,
        3.14,
        datetime.datetime(2026, 1, 1, 12, 30, tzinfo=datetime.timezone.utc),
        datetime.date(2026, 1, 1),
        decimal.Decimal("12.50"),
        uuid.uuid4(),
    ],
)
def test_cursor_roundtrip(value):
    sort = [SortSpec(column="x", direction="asc")]
    cursor = encode_cursor(sort, [value])
    decoded = decode_cursor(cursor, sort)
    assert decoded == [value]


def test_decode_cursor_rejects_mismatched_sort():
    sort = [SortSpec(column="id", direction="asc")]
    cursor = encode_cursor(sort, [1])
    other_sort = [SortSpec(column="id", direction="desc")]
    with pytest.raises(ToolError) as exc:
        decode_cursor(cursor, other_sort)
    assert exc.value.code == "INVALID_CURSOR"


def test_decode_cursor_rejects_garbage():
    with pytest.raises(ToolError) as exc:
        decode_cursor("not-a-real-cursor!!!", [SortSpec(column="id", direction="asc")])
    assert exc.value.code == "INVALID_CURSOR"


def test_keyset_predicate_single_column_ascending():
    sort = [SortSpec(column="id", direction="asc")]
    params = []
    sql = build_keyset_predicate(sort, [10], params)
    # Outer parens wrap the whole OR-chain (a no-op with one clause, but
    # keeps the shape uniform); the value is bound once.
    assert sql == '(("id" > $1))'
    assert params == [10]


def test_keyset_predicate_mixed_direction_or_chain():
    sort = [SortSpec(column="created_at", direction="desc"), SortSpec(column="id", direction="asc")]
    params = []
    sql = build_keyset_predicate(sort, ["2026-01-01", 5], params)
    # Each branch binds its own placeholders -- correctness doesn't require
    # reusing $1 for the repeated equality check, just that every bound
    # value is correct and independently valid SQL.
    assert sql == '(("created_at" < $1) OR ("created_at" = $2 AND "id" > $3))'
    assert params == ["2026-01-01", "2026-01-01", 5]
