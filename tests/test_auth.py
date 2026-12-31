"""Token checks in HTTP mode, without a database or an outside service.

Requests go through the real app, SDK included. Each refusal test changes one
thing in a token that otherwise works, so the refusal has one possible cause.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from contextlib import asynccontextmanager

import httpx2
import pytest
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer

from prove_mcp import server, state
from prove_mcp.config import TransportConfig
from token_issuer import ISSUER, KEYS, RESOURCE_URL, UNKNOWN_KEY, make_claims, make_token, serve_keys

BASE_URL = "http://127.0.0.1:8765"
AUTH_SETTINGS = ("MCP_AUTH_ISSUER", "MCP_AUTH_JWKS_URL", "MCP_RESOURCE_URL")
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


@pytest.fixture(scope="module")
def keys_url():
    with serve_keys() as url:
        yield url


@pytest.fixture(autouse=True)
def auth_env(monkeypatch, keys_url):
    for name in ("MCP_HTTP_HOST", "MCP_HTTP_PORT", "MCP_ALLOWED_HOSTS", "MCP_AUTH_AUDIENCE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MCP_TRANSPORT", "http")
    monkeypatch.setenv("MCP_AUTH_ISSUER", ISSUER)
    monkeypatch.setenv("MCP_AUTH_JWKS_URL", keys_url)
    monkeypatch.setenv("MCP_RESOURCE_URL", RESOURCE_URL)


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    async def nothing():
        return None

    monkeypatch.setattr(state, "initialize", nothing)
    monkeypatch.setattr(state, "shutdown", nothing)


@pytest.fixture
def run_calls(monkeypatch):
    """Records MCPServer.run() calls instead of serving."""
    calls = []
    monkeypatch.setattr(MCPServer, "run", lambda self, *args, **kwargs: calls.append((self, args, kwargs)))
    return calls


@asynccontextmanager
async def http_client(token: str | None = None):
    config = TransportConfig.from_env()
    app = server.create_server(config.auth).streamable_http_app(**server.http_options(config))
    headers = {"authorization": f"Bearer {token}"} if token else {}
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app), base_url=BASE_URL, headers=headers
        ) as client:
            yield client


async def send(token: str | None = None, path: str = "/mcp", **headers):
    async with http_client(token) as client:
        return await client.post(
            path, json=INITIALIZE, headers={"accept": "application/json, text/event-stream", **headers}
        )


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def handmade_token(header: dict, sign=lambda signed: b"") -> str:
    """For tokens PyJWT refuses to make."""
    signed = f"{b64(json.dumps(header).encode())}.{b64(json.dumps(make_claims()).encode())}"
    return f"{signed}.{b64(sign(signed.encode()))}"


# --- accepted ---------------------------------------------------------- #


async def test_valid_token_lists_the_tools():
    async with http_client(make_token()) as http:
        async with Client(
            streamable_http_client(f"{BASE_URL}/mcp", http_client=http), mode="2026-07-28"
        ) as client:
            assert len((await client.list_tools()).tools) == 8


@pytest.mark.parametrize("alg", ["RS256", "PS256", "ES256"])
async def test_allowed_algorithms(alg):
    assert (await send(make_token(alg))).status_code == 200


@pytest.mark.parametrize(
    "changes",
    [
        {"scope": "other provenance.read"},
        {"scope": None, "scp": "provenance.read other"},
        {"scope": None, "scp": ["provenance.read"]},
        {"aud": ["https://other.example", RESOURCE_URL]},
        {"client_id": None, "azp": "agent-1"},
        {"client_id": None, "appid": "agent-1"},
    ],
)
async def test_other_ways_issuers_write_the_same_thing(changes):
    assert (await send(make_token(**changes))).status_code == 200


async def test_audience_setting_replaces_the_resource_url(monkeypatch):
    monkeypatch.setenv("MCP_AUTH_AUDIENCE", "api://contracts")
    assert (await send(make_token(aud="api://contracts"))).status_code == 200
    assert (await send(make_token())).status_code == 401


# --- 401 --------------------------------------------------------------- #


async def test_no_token():
    response = await send()
    assert response.status_code == 401
    # Tells the client where to find out who issues tokens.
    assert "resource_metadata=" in response.headers["www-authenticate"]


@pytest.mark.parametrize(
    "changes",
    [
        {"exp": int(time.time()) - 5},
        {"exp": None},
        {"iss": "https://other.example"},
        {"iss": ISSUER + "/"},
        {"iss": None},
        {"aud": "https://other.example/mcp"},
        {"aud": RESOURCE_URL + "/other"},
        {"aud": None},
        {"nbf": int(time.time()) + 3600},
        {"client_id": None},
        {"client_id": ""},
        {"client_id": 7},
    ],
    ids=str,
)
async def test_bad_claim(changes):
    assert (await send(make_token(**changes))).status_code == 401


async def test_signed_by_an_unknown_key():
    # Claims to be the published RS256 key, but isn't.
    assert (await send(make_token(key=UNKNOWN_KEY))).status_code == 401


async def test_unsigned():
    assert (await send(handmade_token({"alg": "none", "kid": "RS256"}))).status_code == 401


async def test_public_key_used_as_a_shared_secret():
    secret = KEYS["RS256"].public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    token = handmade_token(
        {"alg": "HS256", "kid": "RS256"}, lambda signed: hmac.new(secret, signed, hashlib.sha256).digest()
    )
    assert (await send(token)).status_code == 401


@pytest.mark.parametrize("token", ["x", "a.b.c", "é.é.é".encode().decode("latin-1")])
async def test_not_a_token(token):
    async with http_client() as client:
        response = await client.post(
            "/mcp", json=INITIALIZE, headers={b"authorization": b"Bearer " + token.encode("latin-1")}
        )
    assert response.status_code == 401


async def test_token_in_the_address_is_not_accepted():
    assert (await send(path=f"/mcp?access_token={make_token()}")).status_code == 401


async def test_refused_when_the_keys_cannot_be_fetched(monkeypatch, caplog):
    monkeypatch.setenv("MCP_AUTH_JWKS_URL", "http://127.0.0.1:1/keys")
    assert (await send(make_token())).status_code == 401
    assert "MCP_AUTH_JWKS_URL" in caplog.text  # an outage must not look like bad tokens


# --- 403 --------------------------------------------------------------- #


@pytest.mark.parametrize("scope", [None, "", "other", "provenance.reader", "provenance", "PROVENANCE.READ"])
async def test_missing_scope(scope):
    response = await send(make_token(scope=scope))
    assert response.status_code == 403
    assert "insufficient_scope" in response.headers["www-authenticate"]


# --- around the checks ------------------------------------------------- #


async def test_unknown_host_is_refused_even_with_a_valid_token():
    assert (await send(make_token(), host="evil.example")).status_code == 421


async def test_the_public_name_is_an_allowed_host():
    assert (await send(make_token(), host="data.example")).status_code == 200


async def test_pages_that_need_no_token():
    async with http_client() as client:
        assert (await client.get("/healthz")).json() == {"status": "ok"}
        metadata = (await client.get("/.well-known/oauth-protected-resource/mcp")).json()
    assert metadata["resource"] == RESOURCE_URL
    assert metadata["authorization_servers"] == [ISSUER]
    assert metadata["scopes_supported"] == ["provenance.read"]


async def test_tokens_are_not_logged(caplog):
    caplog.set_level(logging.DEBUG)
    tokens = [make_token(), make_token(iss="https://other.example"), make_token(scope="other"), "not-a-token-1234"]
    assert [(await send(t)).status_code for t in tokens] == [200, 401, 403, 401]
    assert "InvalidIssuerError" in caplog.text  # the refusal itself is logged
    for token in tokens:
        for part in token.split("."):
            assert part not in caplog.text


# --- settings ---------------------------------------------------------- #


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.10"])
def test_public_address_is_allowed_with_auth(monkeypatch, run_calls, host):
    monkeypatch.setenv("MCP_HTTP_HOST", host)
    server.main()
    ((started, args, kwargs),) = run_calls
    assert args == ("streamable-http",) and kwargs["host"] == host
    # The server that starts is the one with the checks on.
    assert started.settings.auth.required_scopes == ["provenance.read"]


@pytest.mark.parametrize("missing", AUTH_SETTINGS)
@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
def test_partial_auth_settings_stop_the_server(monkeypatch, run_calls, missing, host):
    monkeypatch.setenv("MCP_HTTP_HOST", host)
    monkeypatch.setenv(missing, "")
    with pytest.raises(SystemExit, match=missing):
        server.main()
    assert run_calls == []


def test_audience_alone_stops_the_server(monkeypatch, run_calls):
    for name in AUTH_SETTINGS:
        monkeypatch.delenv(name)
    monkeypatch.setenv("MCP_AUTH_AUDIENCE", "api://contracts")
    with pytest.raises(SystemExit, match="MCP_AUTH_ISSUER"):
        server.main()
    assert run_calls == []


@pytest.mark.parametrize("name", AUTH_SETTINGS)
@pytest.mark.parametrize(
    "value", ["http://issuer.example", "http://localhost.example.com", "issuer.example", "ftp://x", "https://"]
)
def test_auth_urls_must_be_https(monkeypatch, run_calls, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit, match=name):
        server.main()
    assert run_calls == []


def test_localhost_without_auth_still_starts_but_warns(monkeypatch, run_calls, caplog):
    for name in AUTH_SETTINGS:
        monkeypatch.delenv(name)
    server.main()
    assert len(run_calls) == 1
    assert "without token checks" in caplog.text


def test_stdio_ignores_auth_settings(monkeypatch, run_calls):
    monkeypatch.setenv("MCP_TRANSPORT", "stdio")
    monkeypatch.setenv("MCP_AUTH_ISSUER", "nonsense")
    server.main()
    assert run_calls == [(server.mcp, (), {})]
