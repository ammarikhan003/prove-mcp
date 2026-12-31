"""MCP server entrypoint.

Every @mcp.tool() function here is a thin wrapper: validate nothing itself
(that's query_engine.py's job via Pydantic-typed parameters), call into
query_engine, catch ToolError, run the result through to_jsonable. Business
logic lives in query_engine.py so it's testable without an MCP transport.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import query_engine, state
from .config import TransportConfig
from .errors import ToolError
from .models import AggregateSpec, Filter, SortSpec
from .serialization import to_jsonable

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def app_lifespan(_server: MCPServer) -> AsyncIterator[None]:
    await state.initialize()
    try:
        yield
    finally:
        await state.shutdown()


mcp = MCPServer(
    "prove-mcp",
    instructions=(
        "Structured, read-only access to a PostgreSQL database with per-cell "
        "provenance. Call list_tables and describe_table before querying a "
        "table you haven't inspected yet. Every row-oriented result carries a "
        "row_ref (primary key) and column-level source metadata; multi-row "
        "results also carry a query_id you can hand to get_provenance for "
        "full lineage detail."
    ),
    lifespan=app_lifespan,
)


async def _run_tool(name: str, coro) -> dict[str, Any]:
    try:
        result = await coro
    except ToolError as exc:
        logger.info("tool %s failed: %s", name, exc.code)
        return exc.to_dict()
    return to_jsonable(result)


@mcp.tool()
async def list_tables(schema_filter: str | None = None, name_contains: str | None = None) -> dict:
    """List tables and views this server exposes, with row-count estimates.

    Call this first to discover what's queryable before asking for a
    specific table. Tables with primary_key: null cannot support row-level
    provenance and are rejected by get_row/query_rows/query_related.
    """
    return await _run_tool(
        "list_tables", query_engine.list_tables(state.get(), schema_filter, name_contains)
    )


@mcp.tool()
async def describe_table(table: str) -> dict:
    """Get column types, keys, and relationship names for one table.

    Call this before filtering/sorting on a table you haven't inspected, or
    before using query_related (relationship names come from here).
    """
    return await _run_tool("describe_table", query_engine.describe_table(state.get(), table))


@mcp.tool()
async def count_rows(table: str, filters: list[Filter] | None = None) -> dict:
    """Count rows matching optional filters, without fetching them.

    Use this to size a query before calling query_rows, or to answer a
    "how many" question directly.
    """
    return await _run_tool("count_rows", query_engine.count_rows(state.get(), table, filters))


@mcp.tool()
async def get_row(table: str, primary_key: dict[str, Any], columns: list[str] | None = None) -> dict:
    """Fetch a single row by its primary key.

    Prefer this over query_rows when you already know the identifying
    key(s) -- it's the most precise, unambiguously-attributed way to pull
    one record.
    """
    return await _run_tool("get_row", query_engine.get_row(state.get(), table, primary_key, columns))


@mcp.tool()
async def query_rows(
    table: str,
    columns: list[str] | None = None,
    filters: list[Filter] | None = None,
    sort: list[SortSpec] | None = None,
    limit: int | None = None,
    cursor: str | None = None,
) -> dict:
    """Filter, sort, and page through rows in a single table.

    Returns rows plus column-level provenance (source table/column) and a
    row_ref (primary key) per row, so every returned value can be traced
    back to its source. For row counts only, use count_rows first -- don't
    page through everything just to count it.
    """
    return await _run_tool(
        "query_rows", query_engine.query_rows(state.get(), table, columns, filters, sort, limit, cursor)
    )


@mcp.tool()
async def query_related(
    from_table: str,
    from_primary_key: dict[str, Any],
    relationship: str,
    filters: list[Filter] | None = None,
    sort: list[SortSpec] | None = None,
    limit: int | None = None,
    cursor: str | None = None,
) -> dict:
    """Fetch rows related to a given row via one named foreign-key hop.

    E.g. "orders for this customer" or "the customer for this order". Call
    describe_table on from_table first to see valid relationship names --
    this tool follows exactly one relationship per call rather than
    arbitrary multi-table joins, so every returned row still traces to
    exactly one physical source row.
    """
    return await _run_tool(
        "query_related",
        query_engine.query_related(
            state.get(), from_table, from_primary_key, relationship, filters, sort, limit, cursor
        ),
    )


@mcp.tool()
async def aggregate_rows(
    table: str,
    aggregates: list[AggregateSpec],
    group_by: list[str] | None = None,
    filters: list[Filter] | None = None,
    sort: list[SortSpec] | None = None,
    limit: int | None = None,
) -> dict:
    """Compute grouped aggregates (count/sum/avg/min/max) in the database.

    Use this instead of fetching many rows and aggregating them yourself --
    it's cheaper, and the provenance correctly reflects that the value
    summarizes a filtered row set (contributing_row_count), not one primary
    key.
    """
    return await _run_tool(
        "aggregate_rows",
        query_engine.aggregate_rows(state.get(), table, group_by, aggregates, filters, sort, limit),
    )


@mcp.tool()
async def get_provenance(query_id: str) -> dict:
    """Retrieve full lineage detail for a previous query_id.

    Returns the exact filters/sort/columns used, snapshot time, and row
    counts for a past query_rows/query_related/aggregate_rows call. Use
    this when you need to double-check or justify a specific claim beyond
    the inline provenance already returned with that call's result.
    """
    return await _run_tool("get_provenance", query_engine.get_provenance(state.get(), query_id))


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_request: Request) -> JSONResponse:
    """HTTP mode only: startup finished and the process is answering.

    The SDK doesn't check the Host header (or, later, tokens) on custom
    routes, so this must never return anything about the data or settings.
    """
    return JSONResponse({"status": "ok"})


def http_options(config: TransportConfig) -> dict[str, Any]:
    """Options for the SDK's streamable_http_app(), shared by main() and tests."""
    return {
        "json_response": True,
        # No per-client memory, so any copy of the server can answer any
        # request. Only affects clients older than protocol 2026-07-28.
        "stateless_http": True,
        # No allowed_origins: requests from web pages are refused.
        "transport_security": TransportSecuritySettings(allowed_hosts=config.allowed_hosts),
    }


def main() -> None:
    try:
        config = TransportConfig.from_env()
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc

    if config.transport == "http":
        mcp.run("streamable-http", host=config.host, port=config.port, **http_options(config))
    else:
        mcp.run()


if __name__ == "__main__":
    main()
