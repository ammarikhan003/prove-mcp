from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest

from prove_mcp.models import ColumnInfo, TableDetail
from require_no_skips import pytest_sessionfinish  # noqa: F401  (a pytest hook)


@pytest.fixture
def orders_table() -> TableDetail:
    return TableDetail(
        schema_name="public",
        table_name="orders",
        kind="table",
        description="Customer orders",
        primary_key=("id",),
        columns=(
            ColumnInfo("id", "integer", False, True, False),
            ColumnInfo("customer_id", "integer", False, False, True),
            ColumnInfo("total_cents", "integer", False, False, False),
            ColumnInfo("created_at", "timestamp without time zone", False, False, False),
            ColumnInfo("status", "text", True, False, False),
        ),
        relationships=(),
    )
