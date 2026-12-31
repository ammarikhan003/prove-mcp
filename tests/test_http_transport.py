"""HTTP mode without a database or tokens: settings, the localhost-only rule,
and the request checks in front of /mcp. tests/test_auth.py covers tokens.

The app is the real one, built with the same options main() uses, but the
lifespan's pool setup is stubbed out. tests/test_http_integration.py covers
real processes against a real Postgres.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

import httpx2
import pytest
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client

from prove_mcp import server, state
from prove_mcp.config import TransportConfig

BASE_URL = "http://127.0.0.1:8765"
TOOLS = {
    "list_tables",
    "describe_table",
    "count_rows",
    "get_row",
    "query_rows",
    "query_related",
    "aggregate_rows",
    "get_provenance",
}
PUBLIC_HOSTS = ["0.0.0.0", "::", "192.168.1.10", "example.com", "localhost.example.com"]
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in [name for name in os.environ if name.startswith("MCP_")]:
        monkeypatch.delenv(name)


@pytest.fixture
def run_calls(monkeypatch):
    """Records mcp.run() calls instead of serving."""
    calls = []
    monkeypatch.setattr(server.mcp, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    return calls


@pytest.fixture
def no_database(monkeypatch):
    async def nothing():
        return None

    monkeypatch.setattr(state, "initialize", nothing)
    monkeypatch.setattr(state, "shutdown", nothing)


@asynccontextmanager
async def http_client(monkeypatch):
    monkeypatch.setenv("MCP_TRANSPORT", "http")
    app = server.mcp.streamable_http_app(**server.http_options(TransportConfig.from_env()))
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url=BASE_URL) as client:
            yield client


async def post_initialize(client, **headers):
    return await client.post(
        "/mcp", json=INITIALIZE, headers={"accept": "application/json, text/event-stream", **headers}
    )


# --- settings ---------------------------------------------------------- #


def test_defaults_to_stdio():
    assert TransportConfig.from_env().transport == "stdio"


def test_http_defaults(monkeypatch):
    monkeypatch.setenv("MCP_TRANSPORT", "http")
    cfg = TransportConfig.from_env()
    assert (cfg.transport, cfg.host, cfg.port) == ("http", "127.0.0.1", 8765)
    assert cfg.allowed_hosts == ["127.0.0.1:8765", "localhost:8765", "[::1]:8765"]


def test_unknown_transport_is_rejected(monkeypatch):
    monkeypatch.setenv("MCP_TRANSPORT", "sse")
    with pytest.raises(RuntimeError, match="MCP_TRANSPORT"):
        TransportConfig.from_env()


@pytest.mark.parametrize("port", ["0", "65536", "-1", "abc"])
def test_bad_port_is_rejected(monkeypatch, port):
    monkeypatch.setenv("MCP_TRANSPORT", "http")
    monkeypatch.setenv("MCP_HTTP_PORT", port)
    with pytest.raises(RuntimeError, match="MCP_HTTP_PORT"):
        TransportConfig.from_env()


@pytest.mark.parametrize("host", PUBLIC_HOSTS)
def test_public_address_is_refused(monkeypatch, host):
    monkeypatch.setenv("MCP_TRANSPORT", "http")
    monkeypatch.setenv("MCP_HTTP_HOST", host)
    # Allowing the Host header must not allow the address.
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", host)
    with pytest.raises(RuntimeError, match="localhost"):
        TransportConfig.from_env()


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_localhost_names_are_accepted(monkeypatch, host):
    monkeypatch.setenv("MCP_TRANSPORT", "http")
    monkeypatch.setenv("MCP_HTTP_HOST", host)
    assert TransportConfig.from_env().host == host


def test_stdio_ignores_http_settings(monkeypatch):
    monkeypatch.setenv("MCP_HTTP_HOST", "0.0.0.0")
    monkeypatch.setenv("MCP_HTTP_PORT", "abc")
    assert TransportConfig.from_env().transport == "stdio"


# --- main() ------------------------------------------------------------ #


def test_main_without_settings_runs_stdio_as_before(run_calls):
    server.main()
    assert run_calls == [((), {})]


def test_main_http_uses_the_checked_options(monkeypatch, run_calls):
    monkeypatch.setenv("MCP_TRANSPORT", "http")
    server.main()
    ((args, kwargs),) = run_calls
    assert args == ("streamable-http",)
    assert (kwargs["host"], kwargs["port"], kwargs["json_response"]) == ("127.0.0.1", 8765, True)
    assert kwargs["transport_security"].enable_dns_rebinding_protection


def test_main_refuses_public_address_before_listening(monkeypatch, run_calls):
    monkeypatch.setenv("MCP_TRANSPORT", "http")
    monkeypatch.setenv("MCP_HTTP_HOST", "0.0.0.0")
    with pytest.raises(SystemExit) as exc:
        server.main()
    assert exc.value.code not in (0, None)
    assert run_calls == []


# --- requests ---------------------------------------------------------- #


async def test_client_lists_the_tools_on_2026_07_28(monkeypatch, no_database):
    async with http_client(monkeypatch) as http:
        transport = streamable_http_client(f"{BASE_URL}/mcp", http_client=http)
        async with Client(transport, mode="2026-07-28") as client:
            assert client.protocol_version == "2026-07-28"
            tools = (await client.list_tools()).tools
    assert len(tools) == 8
    assert {t.name for t in tools} == TOOLS


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8765", "127.0.0.1", "127.0.0.1:9999"])
async def test_unknown_host_is_refused(monkeypatch, no_database, host):
    async with http_client(monkeypatch) as http:
        # The same request is fine with the right Host, so Host is the reason.
        assert (await post_initialize(http)).status_code == 200
        assert (await post_initialize(http, host=host)).status_code == 421


async def test_unknown_host_is_refused_on_2026_07_28(monkeypatch, no_database):
    # The SDK serves this version through a separate code path.
    async with http_client(monkeypatch) as http:
        response = await post_initialize(http, host="evil.example", **{"mcp-protocol-version": "2026-07-28"})
    assert response.status_code == 421


async def test_allowed_hosts_setting_replaces_the_default(monkeypatch, no_database):
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "data.example:443")
    async with http_client(monkeypatch) as http:
        assert (await post_initialize(http, host="data.example:443")).status_code == 200
        assert (await post_initialize(http)).status_code == 421


async def test_browser_origin_is_refused(monkeypatch, no_database):
    async with http_client(monkeypatch) as http:
        assert (await post_initialize(http, origin="http://evil.example")).status_code == 403


async def test_healthz(monkeypatch, no_database):
    async with http_client(monkeypatch) as http:
        response = await http.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_older_clients_get_no_session(monkeypatch, no_database):
    # A session would live in one copy's memory and break on another copy.
    async with http_client(monkeypatch) as http:
        response = await post_initialize(http)
    assert response.status_code == 200
    assert "mcp-session-id" not in response.headers
