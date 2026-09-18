"""Integration test: AGENT_DATABASE_URL must be blocked by real Postgres
role privileges, not merely by our own pool's session-level
`SET default_transaction_read_only = on`.

Why this matters: `db.create_agent_pool` sets that session flag on every
connection it hands out, and that flag alone makes writes fail (with
`ReadOnlySQLTransactionError`) even against a role with full write grants
-- e.g. a misconfigured setup where AGENT_DATABASE_URL points at a
superuser. That would make the read-only guarantee entirely dependent on
our own application code remembering to set the flag, with no independent
enforcement underneath it. This test bypasses our pool (plain
`asyncpg.connect`, no init callback) so a write attempt exercises the
role's actual GRANTs. It must fail with `InsufficientPrivilegeError`
(Postgres error 42501, a real privilege check) -- if it raises
`ReadOnlySQLTransactionError` instead, that means nothing was reached
before the role-level check, i.e. the role likely has real write grants
and is only blocked by whatever session flag the connecting client
happens to set.

Requires a live Postgres with the mcp_agent role set up per
sql/audit_schema.sql's role template (SELECT-only on the data schemas).
Skipped unless both AGENT_DATABASE_URL (the role under test) and
TEST_SUPERUSER_DATABASE_URL (a privileged connection, used only to create
and drop a scratch table) are set -- e.g.:

    AGENT_DATABASE_URL=postgresql://mcp_agent:...@localhost:5433/prove \\
    TEST_SUPERUSER_DATABASE_URL=postgresql://postgres@localhost:5433/prove \\
    pytest tests/test_agent_role_privileges.py
"""

from __future__ import annotations

import os

import asyncpg
import pytest

AGENT_DSN = os.environ.get("AGENT_DATABASE_URL")
SUPERUSER_DSN = os.environ.get("TEST_SUPERUSER_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not (AGENT_DSN and SUPERUSER_DSN),
    reason=(
        "requires a live Postgres: set AGENT_DATABASE_URL (the mcp_agent role) "
        "and TEST_SUPERUSER_DATABASE_URL (privileged, for scratch-table setup)"
    ),
)

SCRATCH_TABLE = "privilege_check_scratch"


@pytest.fixture
async def scratch_table():
    admin = await asyncpg.connect(SUPERUSER_DSN)
    await admin.execute(f"DROP TABLE IF EXISTS {SCRATCH_TABLE}")
    await admin.execute(f"CREATE TABLE {SCRATCH_TABLE} (id int PRIMARY KEY, note text)")
    await admin.execute(f"INSERT INTO {SCRATCH_TABLE} VALUES (1, 'seed')")
    try:
        yield SCRATCH_TABLE
    finally:
        await admin.execute(f"DROP TABLE IF EXISTS {SCRATCH_TABLE}")
        await admin.close()


@pytest.fixture
async def agent_conn():
    # Deliberately NOT db.create_agent_pool -- see module docstring.
    conn = await asyncpg.connect(AGENT_DSN)
    try:
        yield conn
    finally:
        await conn.close()


async def test_agent_role_cannot_insert(agent_conn, scratch_table):
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await agent_conn.execute(f"INSERT INTO {scratch_table} (id, note) VALUES (2, 'x')")


async def test_agent_role_cannot_update(agent_conn, scratch_table):
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await agent_conn.execute(f"UPDATE {scratch_table} SET note = 'x' WHERE id = 1")


async def test_agent_role_cannot_delete(agent_conn, scratch_table):
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await agent_conn.execute(f"DELETE FROM {scratch_table} WHERE id = 1")


async def test_agent_role_cannot_create_table(agent_conn):
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await agent_conn.execute("CREATE TABLE should_not_be_creatable (id int)")


async def test_agent_role_can_still_select(agent_conn, scratch_table):
    # Confirms the role isn't just locked out of everything -- it can read
    # (matching the documented SELECT-only grant), it just can't write.
    row = await agent_conn.fetchrow(f"SELECT note FROM {scratch_table} WHERE id = 1")
    assert row["note"] == "seed"
