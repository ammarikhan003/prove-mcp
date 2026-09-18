"""Provenance audit trail: a Postgres table, written through a connection
pool the agent never touches.

The split is the point, not an implementation detail:

  - The agent's connection (db.py) is read-only at the session level. It
    cannot write audit.query_log, or anything else.
  - This module's pool authenticates separately (AUDIT_DATABASE_URL) and,
    in a properly configured deployment, is granted INSERT/SELECT/DELETE
    on the `audit` schema *only* -- no access to data schemas at all
    (see sql/audit_schema.sql for the role template).
  - Every write here happens as a side effect of a read tool call
    (query_rows / query_related / aggregate_rows persisting what they did,
    for later lookup via get_provenance) -- there is no tool that lets the
    agent directly write arbitrary audit rows.

"Read-only" describes what the agent can do to the data, not a promise
that the server never writes anything. See README.md "The read-only
split" for the operator-facing version of this note.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

import asyncpg

logger = logging.getLogger(__name__)

_SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS audit;

CREATE TABLE IF NOT EXISTS audit.query_log (
    query_id               uuid PRIMARY KEY,
    tool_name              text NOT NULL,
    tables                 text[] NOT NULL,
    filters                jsonb,
    sort                   jsonb,
    columns                jsonb,
    row_limit              integer,
    row_count_returned     integer,
    contributing_row_count bigint,
    as_of                  timestamptz NOT NULL,
    created_at             timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS query_log_created_at_idx ON audit.query_log (created_at);
"""


async def create_audit_pool(dsn: str, *, min_size: int, max_size: int) -> asyncpg.Pool:
    return await asyncpg.create_pool(dsn=dsn, min_size=min_size, max_size=max_size)


async def ensure_schema(pool: asyncpg.Pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute(_SCHEMA_SQL)


async def record_query(
    pool: asyncpg.Pool,
    *,
    tool_name: str,
    tables: list[str],
    filters: Any,
    sort: Any,
    columns: Any,
    row_limit: int | None,
    row_count_returned: int | None,
    contributing_row_count: int | None,
    as_of: datetime,
) -> str:
    query_id = str(uuid.uuid4())
    await pool.execute(
        """
        INSERT INTO audit.query_log (
            query_id, tool_name, tables, filters, sort, columns,
            row_limit, row_count_returned, contributing_row_count, as_of
        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
        """,
        uuid.UUID(query_id),
        tool_name,
        tables,
        json.dumps(filters, default=str),
        json.dumps(sort, default=str),
        json.dumps(columns, default=str),
        row_limit,
        row_count_returned,
        contributing_row_count,
        as_of,
    )
    return query_id


async def fetch_query(pool: asyncpg.Pool, query_id: str) -> dict[str, Any] | None:
    try:
        qid = uuid.UUID(query_id)
    except ValueError:
        return None
    row = await pool.fetchrow("SELECT * FROM audit.query_log WHERE query_id = $1", qid)
    if row is None:
        return None
    record = dict(row)
    record["query_id"] = str(record["query_id"])
    for key in ("filters", "sort", "columns"):
        if record.get(key) is not None:
            record[key] = json.loads(record[key])
    return record


async def cleanup_loop(pool: asyncpg.Pool, *, retention_days: int, interval_seconds: int) -> None:
    """Background task: deletes audit rows older than the retention
    window. Runs on the audit pool, never on the agent pool."""
    while True:
        try:
            await asyncio.sleep(interval_seconds)
            deleted = await pool.execute(
                "DELETE FROM audit.query_log WHERE created_at < now() - make_interval(days => $1::int)",
                retention_days,
            )
            logger.info("audit retention cleanup: %s", deleted)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - keep the loop alive across transient DB errors
            logger.exception("audit retention cleanup failed; will retry next interval")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
