"""Environment-driven configuration.

Deliberately two DSNs (`agent_dsn` / `audit_dsn`), not one -- see
README.md "The read-only split" for why. In development it's fine to point
both at the same database with different roles (or even the same role);
in production they should be different Postgres roles with disjoint
privileges (template in sql/audit_schema.sql).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from pydantic import AnyHttpUrl, ValidationError


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw else default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_list(name: str, default: list[str]) -> list[str]:
    raw = os.environ.get(name)
    if not raw:
        return default
    return [p.strip() for p in raw.split(",") if p.strip()]


# Without token checks, anyone who can reach the port can read the data, so
# then the server only listens here.
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def _auth_url(name: str) -> tuple[str, AnyHttpUrl]:
    """The setting as written (issuers are compared exactly) and parsed."""
    raw = os.environ[name].strip()
    try:
        url = AnyHttpUrl(raw)
    except ValidationError:
        raise RuntimeError(f"{name} must be a full https:// URL") from None
    if url.scheme != "https" and (url.host or "").strip("[]") not in _LOCAL_HOSTS:
        raise RuntimeError(f"{name} must use https, except on localhost")
    return raw, url


@dataclass(frozen=True)
class AuthConfig:
    """Whose tokens HTTP mode accepts. See auth.py."""

    issuer: str
    jwks_url: str  # the issuer's public keys
    resource_url: str  # this server's /mcp address, as clients see it
    audience: str  # what a token's `aud` must contain
    host: str  # the Host header clients of resource_url send

    @classmethod
    def from_env(cls) -> "AuthConfig | None":
        """None if nothing is set. Setting only part is an error, so that a
        typo can't quietly turn the checks off."""
        required = ("MCP_AUTH_ISSUER", "MCP_AUTH_JWKS_URL", "MCP_RESOURCE_URL")
        audience = os.environ.get("MCP_AUTH_AUDIENCE", "").strip()
        missing = [name for name in required if not os.environ.get(name, "").strip()]
        if len(missing) == len(required) and not audience:
            return None
        if missing:
            raise RuntimeError(f"Token checks are only partly set up. Also set {', '.join(missing)}")

        issuer, _ = _auth_url("MCP_AUTH_ISSUER")
        jwks_url, _ = _auth_url("MCP_AUTH_JWKS_URL")
        resource_url, parsed = _auth_url("MCP_RESOURCE_URL")
        default_port = 443 if parsed.scheme == "https" else 80
        host = parsed.host or ""
        if parsed.port != default_port:
            host += f":{parsed.port}"
        return cls(issuer, jwks_url, resource_url, audience or resource_url, host)


@dataclass(frozen=True)
class TransportConfig:
    """How clients reach the server. Separate from AppConfig because it's
    needed before the lifespan opens any database connection."""

    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = 8765
    # Host header values accepted on /mcp. This doesn't change which address
    # the server listens on.
    allowed_hosts: list[str] = field(default_factory=list)
    auth: AuthConfig | None = None

    @classmethod
    def from_env(cls) -> "TransportConfig":
        transport = os.environ.get("MCP_TRANSPORT") or "stdio"
        if transport == "stdio":
            return cls()  # the HTTP settings don't apply, so don't let them break stdio
        if transport != "http":
            raise RuntimeError(f"MCP_TRANSPORT must be 'stdio' or 'http', not '{transport}'")

        auth = AuthConfig.from_env()
        host = os.environ.get("MCP_HTTP_HOST") or cls.host
        if auth is None and host not in _LOCAL_HOSTS:
            raise RuntimeError(
                f"MCP_HTTP_HOST is '{host}', but without token checks HTTP mode only listens on "
                f"localhost ({', '.join(_LOCAL_HOSTS)}). Set MCP_AUTH_ISSUER, MCP_AUTH_JWKS_URL and "
                "MCP_RESOURCE_URL to turn them on"
            )

        try:
            port = _env_int("MCP_HTTP_PORT", cls.port)
        except ValueError:
            port = 0
        if not 1 <= port <= 65535:
            raise RuntimeError("MCP_HTTP_PORT must be a number from 1 to 65535")

        hosts = [f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"]
        if auth:
            hosts.append(auth.host)
        return cls(transport, host, port, _env_list("MCP_ALLOWED_HOSTS", hosts), auth)


@dataclass(frozen=True)
class AppConfig:
    # Connection strings. AGENT_DATABASE_URL should authenticate as a
    # Postgres role granted SELECT only on the allowed schemas.
    # AUDIT_DATABASE_URL should authenticate as a role granted INSERT/
    # SELECT/DELETE on the `audit` schema only, and nothing on data
    # schemas. Falls back to AGENT_DATABASE_URL if unset, for quick local
    # setup -- do not do that in production (see README).
    agent_dsn: str = field(default="")
    audit_dsn: str = field(default="")

    # Which Postgres schemas the agent is allowed to see at all. Anything
    # outside this list is invisible to list_tables/describe_table and
    # rejected with TABLE_NOT_ALLOWED if referenced directly.
    allowed_schemas: list[str] = field(default_factory=lambda: ["public"])

    # Enforced at the connection level (`SET statement_timeout`) so a
    # runaway query is killed by Postgres itself, not just abandoned by
    # the client while it keeps consuming server resources.
    statement_timeout_ms: int = 5_000
    idle_in_transaction_timeout_ms: int = 30_000

    default_page_size: int = 50
    max_page_size: int = 500
    # Independent second cap: whichever limit is hit first wins.
    max_response_bytes: int = 200_000

    audit_retention_days: int = 7
    audit_cleanup_interval_seconds: int = 3_600
    # Runs the idempotent CREATE SCHEMA/TABLE IF NOT EXISTS DDL from
    # sql/audit_schema.sql at startup. Convenient for local dev; in
    # production prefer running that file as a migration under a
    # privileged role and setting this to false (see README).
    audit_auto_migrate: bool = True

    schema_cache_ttl_seconds: int = 60

    agent_pool_min_size: int = 1
    agent_pool_max_size: int = 10
    audit_pool_min_size: int = 1
    audit_pool_max_size: int = 5

    @classmethod
    def from_env(cls) -> "AppConfig":
        agent_dsn = os.environ.get("AGENT_DATABASE_URL", "")
        if not agent_dsn:
            raise RuntimeError("AGENT_DATABASE_URL is required")
        audit_dsn = os.environ.get("AUDIT_DATABASE_URL", "") or agent_dsn

        return cls(
            agent_dsn=agent_dsn,
            audit_dsn=audit_dsn,
            allowed_schemas=_env_list("ALLOWED_SCHEMAS", ["public"]),
            statement_timeout_ms=_env_int("STATEMENT_TIMEOUT_MS", 5_000),
            idle_in_transaction_timeout_ms=_env_int("IDLE_IN_TRANSACTION_TIMEOUT_MS", 30_000),
            default_page_size=_env_int("DEFAULT_PAGE_SIZE", 50),
            max_page_size=_env_int("MAX_PAGE_SIZE", 500),
            max_response_bytes=_env_int("MAX_RESPONSE_BYTES", 200_000),
            audit_retention_days=_env_int("AUDIT_RETENTION_DAYS", 7),
            audit_cleanup_interval_seconds=_env_int("AUDIT_CLEANUP_INTERVAL_SECONDS", 3_600),
            audit_auto_migrate=_env_bool("AUDIT_AUTO_MIGRATE", True),
            schema_cache_ttl_seconds=_env_int("SCHEMA_CACHE_TTL_SECONDS", 60),
            agent_pool_min_size=_env_int("AGENT_POOL_MIN_SIZE", 1),
            agent_pool_max_size=_env_int("AGENT_POOL_MAX_SIZE", 10),
            audit_pool_min_size=_env_int("AUDIT_POOL_MIN_SIZE", 1),
            audit_pool_max_size=_env_int("AUDIT_POOL_MAX_SIZE", 5),
        )
