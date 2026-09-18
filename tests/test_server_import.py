"""Importing the server and listing its tools must not touch a database --
config/pool creation only happens inside the lifespan, on mcp.run()."""


async def test_tools_register_without_a_database(monkeypatch):
    monkeypatch.setenv("AGENT_DATABASE_URL", "postgresql://unused/unused")
    from prove_mcp.server import mcp

    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    assert names == {
        "list_tables",
        "describe_table",
        "count_rows",
        "get_row",
        "query_rows",
        "query_related",
        "aggregate_rows",
        "get_provenance",
    }
