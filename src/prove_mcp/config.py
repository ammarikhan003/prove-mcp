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


# HTTP mode has no token checks yet (docs/plan.md, 1.4), so anyone who can
# reach the port can read the data. Until then it only listens here.
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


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

    @classmethod
    def from_env(cls) -> "TransportConfig":
        transport = os.environ.get("MCP_TRANSPORT") or "stdio"
        if transport == "stdio":
            return cls()  # the HTTP settings don't apply, so don't let them break stdio
        if transport != "http":
            raise RuntimeError(f"MCP_TRANSPORT must be 'stdio' or 'http', not '{transport}'")

        host = os.environ.get("MCP_HTTP_HOST") or cls.host
        if host not in _LOCAL_HOSTS:
            raise RuntimeError(
                f"MCP_HTTP_HOST is '{host}', but HTTP mode has no token checks yet, so it only "
                f"listens on localhost: {', '.join(_LOCAL_HOSTS)}"
            )

        try:
            port = _env_int("MCP_HTTP_PORT", cls.port)
        except ValueError:
            port = 0
        if not 1 <= port <= 65535:
            raise RuntimeError("MCP_HTTP_PORT must be a number from 1 to 65535")

        local = [f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"]
        return cls(transport, host, port, _env_list("MCP_ALLOWED_HOSTS", local))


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
