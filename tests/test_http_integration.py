"""Integration test: real `python -m prove_mcp.server` processes against a
real Postgres, connecting as mcp_agent and mcp_audit_writer.

TEST_SUPERUSER_DATABASE_URL is used only to create and drop a scratch table.
Skipped unless it, AGENT_DATABASE_URL and AUDIT_DATABASE_URL are all set --
see README.md "Testing". Don't run at the same time as
test_bootstrap_roles.py, which temporarily changes the roles' passwords.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import asyncpg
import httpx2
import pytest
from mcp.client.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp.client.streamable_http import streamable_http_client

from token_issuer import ISSUER, RESOURCE_URL, make_token, serve_keys

DSNS = {
    name: os.environ.get(name)
    for name in ("AGENT_DATABASE_URL", "AUDIT_DATABASE_URL", "TEST_SUPERUSER_DATABASE_URL")
}

pytestmark = pytest.mark.skipif(
    not all(DSNS.values()), reason=f"requires a live Postgres: set {', '.join(DSNS)}"
)

SERVER = ["-m", "prove_mcp.server"]
# In primary key order. Two per page: page 1 ends inside "east" and page 2
# crosses into "north".
KEYS = [("east", 1), ("east", 2), ("east", 3), ("north", 1), ("north", 2), ("north", 3)]


@pytest.fixture(autouse=True)
def only_the_test_database():
    for name, dsn in DSNS.items():
        parts = urlsplit(dsn)
        if parts.hostname not in {"localhost", "127.0.0.1", "::1"} or parts.port != 5434:
            pytest.fail(f"refusing to run: {name} must point at the local test database on port 5434")


@pytest.fixture
async def orders(only_the_test_database):
    """A table whose key columns are declared in a different order from its columns."""
    name = f"http_test_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(DSNS["TEST_SUPERUSER_DATABASE_URL"])
    try:
        await admin.execute(
            f"CREATE TABLE {name} (note text, order_no int, region text, PRIMARY KEY (region, order_no))"
        )
        # Inserted backwards, so the right order can't come from the heap.
        await admin.executemany(
            f"INSERT INTO {name} (region, order_no, note) VALUES ($1, $2, $3)",
            [(region, no, f"{region}-{no}") for region, no in reversed(KEYS)],
        )
        yield f"public.{name}"
    finally:
        await admin.execute(f"DROP TABLE IF EXISTS {name}")
        await admin.close()


def server_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MCP_")}
    env.update(ALLOWED_SCHEMAS="public", AUDIT_AUTO_MIGRATE="false", **extra)
    return env


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@asynccontextmanager
async def http_server(log=None, **settings):
    """One running copy; yields its /mcp URL. Pass a file as `log` to read its output."""
    port = free_port()
    with contextlib.nullcontext(log) if log else tempfile.TemporaryFile() as log:
        process = subprocess.Popen(
            [sys.executable, *SERVER],
            env=server_env(MCP_TRANSPORT="http", MCP_HTTP_PORT=str(port), **settings),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
        )
        try:
            await wait_until_ready(process, port, log)
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            process.terminate()
            process.wait(timeout=10)


async def wait_until_ready(process, port, log) -> None:
    deadline = time.monotonic() + 30
    async with httpx2.AsyncClient() as client:
        while time.monotonic() < deadline and process.poll() is None:
            try:
                if (await client.get(f"http://127.0.0.1:{port}/healthz")).status_code == 200:
                    return
            except httpx2.TransportError:
                pass
            await asyncio.sleep(0.1)
    log.seek(0)
    pytest.fail(f"server did not start (exit code {process.poll()}):\n{log.read().decode(errors='replace')}")


def connect(url: str) -> Client:
    return Client(url, mode="2026-07-28")


async def call(client: Client, tool: str, **arguments) -> dict:
    result = await client.call_tool(tool, arguments)
    body = json.loads(result.content[0].text)
    assert not result.is_error and "error" not in body, body
    return body


async def test_query_id_from_one_copy_is_readable_from_another(orders):
    async with http_server() as url_a, http_server() as url_b:
        assert url_a != url_b
        async with connect(url_a) as a:
            query_id = (await call(a, "query_rows", table=orders, limit=2))["query_id"]
        async with connect(url_b) as b:
            record = await call(b, "get_provenance", query_id=query_id)
    assert record["query_id"] == query_id
    assert record["tool_name"] == "query_rows"
    assert record["tables"] == [orders]
    assert record["row_count_returned"] == 2


async def test_composite_primary_key_pages_over_http(orders):
    async with http_server() as url, connect(url) as client:
        assert len((await client.list_tools()).tools) == 8
        assert (await call(client, "describe_table", table=orders))["primary_key"] == ["region", "order_no"]

        pages, cursor = [], None
        while len(pages) < len(KEYS):
            # Asking only for `note` shows row_ref carries the key regardless.
            page = await call(client, "query_rows", table=orders, columns=["note"], limit=2, cursor=cursor)
            pages.append(
                [
                    (r["row_ref"]["primary_key"]["region"], r["row_ref"]["primary_key"]["order_no"], r["values"])
                    for r in page["rows"]
                ]
            )
            cursor = page["next_cursor"]
            if cursor is None:
                break

        row = await call(client, "get_row", table=orders, primary_key={"region": "north", "order_no": 2})

    expected = [(region, no, {"note": f"{region}-{no}"}) for region, no in KEYS]
    assert pages == [expected[0:2], expected[2:4], expected[4:6]]
    assert row["row"]["note"] == "north-2"


async def test_tokens_are_checked_and_never_logged(orders):
    good, wrong_issuer, no_scope, in_address = (
        make_token(sub="good"),
        make_token(iss="https://other.example"),
        make_token(scope="other"),
        make_token(sub="address"),
    )
    with serve_keys() as keys_url, tempfile.TemporaryFile() as log:
        settings = {"MCP_AUTH_ISSUER": ISSUER, "MCP_AUTH_JWKS_URL": keys_url, "MCP_RESOURCE_URL": RESOURCE_URL}
        async with http_server(log, **settings) as url:
            async with httpx2.AsyncClient(headers={"authorization": f"Bearer {good}"}) as http:
                async with Client(streamable_http_client(url, http_client=http), mode="2026-07-28") as client:
                    assert len((await call(client, "query_rows", table=orders))["rows"]) == len(KEYS)
            async with httpx2.AsyncClient() as http:
                for token, status in ((wrong_issuer, 401), (no_scope, 403)):
                    response = await http.post(url, json={}, headers={"authorization": f"Bearer {token}"})
                    assert response.status_code == status
                response = await http.post(url, json={}, params={"access_token": in_address})
                assert response.status_code == 401
        log.seek(0)
        output = log.read().decode(errors="replace")

    # The requests and the refusal were logged, so the log is the real one.
    assert output.count("POST /mcp HTTP") >= 4, output
    assert "InvalidIssuerError" in output
    assert "access_token" not in output
    for token in (good, wrong_issuer, no_scope, in_address):
        for part in token.split("."):
            assert part not in output


async def test_stdio_still_works_with_no_transport_settings(orders):
    params = StdioServerParameters(command=sys.executable, args=SERVER, env=server_env())
    async with Client(params) as client:
        assert len((await client.list_tools()).tools) == 8
        assert (await call(client, "count_rows", table=orders))["count"] == len(KEYS)


def test_public_address_stops_the_process():
    result = subprocess.run(
        [sys.executable, *SERVER],
        env=server_env(MCP_TRANSPORT="http", MCP_HTTP_HOST="0.0.0.0", MCP_HTTP_PORT=str(free_port())),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "localhost" in result.stderr
    assert "Uvicorn running" not in result.stderr
