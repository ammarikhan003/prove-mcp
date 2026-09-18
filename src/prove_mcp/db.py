"""Agent-facing connection pool.

This is the connection the agent's tool calls actually run queries on.
Read-only is enforced at the session level on every connection the pool
hands out -- `SET default_transaction_read_only = on` -- in addition to
whatever the Postgres role's own grants are (that role should be SELECT-
only too; see sql/audit_schema.sql for the role template). Two independent
layers: an app-level bug can't turn into a write even if the role were
accidentally over-permissioned, and a role misconfiguration can't turn
into a write even if this code had a bug.

`statement_timeout` is set the same way, for the same reason: QUERY_TIMEOUT
needs to be something Postgres itself enforces, not an asyncio-level
`wait_for` that abandons the client side while the query keeps running on
the server.
"""

from __future__ import annotations

import asyncpg


def make_agent_init(statement_timeout_ms: int, idle_in_transaction_timeout_ms: int):
    async def _init(conn: asyncpg.Connection) -> None:
        await conn.execute("SET default_transaction_read_only = on")
        await conn.execute(f"SET statement_timeout = {int(statement_timeout_ms)}")
        await conn.execute(f"SET idle_in_transaction_session_timeout = {int(idle_in_transaction_timeout_ms)}")

    return _init


async def create_agent_pool(
    dsn: str,
    *,
    statement_timeout_ms: int,
    idle_in_transaction_timeout_ms: int,
    min_size: int,
    max_size: int,
) -> asyncpg.Pool:
    return await asyncpg.create_pool(
        dsn=dsn,
        init=make_agent_init(statement_timeout_ms, idle_in_transaction_timeout_ms),
        min_size=min_size,
        max_size=max_size,
    )
