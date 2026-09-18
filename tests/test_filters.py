import pytest

from prove_mcp.errors import ToolError
from prove_mcp.filters import build_filter_predicate, build_where_clause
from prove_mcp.models import Filter


def test_equality_filter_parameterizes_value(orders_table):
    params = []
    sql = build_filter_predicate(orders_table, Filter(column="status", op="=", value="shipped"), params)
    assert sql == '"status" = $1'
    assert params == ["shipped"]


def test_in_filter_uses_any(orders_table):
    params = []
    sql = build_filter_predicate(orders_table, Filter(column="id", op="in", value=[1, 2, 3]), params)
    assert sql == '"id" = ANY($1)'
    assert params == [[1, 2, 3]]


def test_in_filter_rejects_empty_list(orders_table):
    with pytest.raises(ToolError) as exc:
        build_filter_predicate(orders_table, Filter(column="id", op="in", value=[]), [])
    assert exc.value.code == "INVALID_FILTER"


def test_in_filter_rejects_non_list(orders_table):
    with pytest.raises(ToolError) as exc:
        build_filter_predicate(orders_table, Filter(column="id", op="in", value=5), [])
    assert exc.value.code == "INVALID_FILTER"


def test_ilike_filter_parameterizes_value(orders_table):
    params = []
    sql = build_filter_predicate(orders_table, Filter(column="status", op="ilike", value="%SHIP%"), params)
    assert sql == '"status" ILIKE $1'
    assert params == ["%SHIP%"]


def test_is_null_ignores_value(orders_table):
    params = []
    sql = build_filter_predicate(orders_table, Filter(column="status", op="is_null"), params)
    assert sql == '"status" IS NULL'
    assert params == []


def test_missing_value_for_comparison_op_raises(orders_table):
    with pytest.raises(ToolError) as exc:
        build_filter_predicate(orders_table, Filter(column="total_cents", op=">"), [])
    assert exc.value.code == "INVALID_FILTER"


def test_unknown_column_raises_with_hint(orders_table):
    with pytest.raises(ToolError) as exc:
        build_filter_predicate(orders_table, Filter(column="statuz", op="="), [])
    assert exc.value.code == "COLUMN_NOT_FOUND"
    assert "status" in (exc.value.hint or "")


def test_where_clause_ands_multiple_filters(orders_table):
    params = []
    clause = build_where_clause(
        orders_table,
        [Filter(column="status", op="=", value="shipped"), Filter(column="total_cents", op=">", value=100)],
        params,
    )
    assert clause == '"status" = $1 AND "total_cents" > $2'
    assert params == ["shipped", 100]


def test_where_clause_empty_when_no_filters(orders_table):
    params = []
    assert build_where_clause(orders_table, None, params) == ""
    assert params == []
