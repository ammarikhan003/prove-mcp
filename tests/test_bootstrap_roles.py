"""Integration test: sql/bootstrap_roles.sql, run the way README.md says,
must actually create the two roles -- and must fail loudly, not silently,
when it can't.

The original script set passwords inside `DO $$ ... $$` blocks, where psql
never substitutes `:'variables'`. Every statement errored, psql carried on,
and the exit code was still 0, so nothing was created and nothing said so.

How these tests stay honest and contained:

- They run the real `psql` against the real scripts, passing arguments as a
  list so no shell quoting is involved.
- Passwords are checked by connecting from the host over TCP on 5434. Inside
  the container the postgres image trusts local connections, so any password
  would work there; a wrong password that must be refused proves we are
  really hitting the password check.
- Each test runs in its own scratch database, dropped afterwards. The roles
  are cluster-wide: if a test created them it drops them, otherwise it puts
  their passwords back from AGENT_DATABASE_URL / AUDIT_DATABASE_URL so
  tests/test_agent_role_privileges.py can still connect in the same run.
- They refuse to run against anything but the local test database on 5434.

Skipped unless TEST_SUPERUSER_DATABASE_URL is set and psql is on PATH --
see README.md "Testing".
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import asyncpg
import pytest

SUPERUSER_DSN = os.environ.get("TEST_SUPERUSER_DATABASE_URL")
AGENT_DSN = os.environ.get("AGENT_DATABASE_URL")
AUDIT_DSN = os.environ.get("AUDIT_DATABASE_URL")
PSQL = shutil.which("psql")

TEST_HOSTS = {"localhost", "127.0.0.1", "::1"}
TEST_PORT = 5434

pytestmark = pytest.mark.skipif(
    not (SUPERUSER_DSN and PSQL),
    reason="requires the test Postgres on 5434 and psql on PATH: set TEST_SUPERUSER_DATABASE_URL",
)

SQL_DIR = Path(__file__).resolve().parents[1] / "sql"
ROLES = ("mcp_agent", "mcp_audit_writer")
AGENT_PW = "test agent pw"
AUDIT_PW = "test audit pw"
QUOTE_PW = "o'brien pw"


def _password(dsn: str | None) -> str | None:
    if not dsn:
        return None
    pw = urlsplit(dsn).password
    return unquote(pw) if pw is not None else None


def _dsn(user: str | None = None, password: str | None = None, dbname: str | None = None) -> str:
    parts = urlsplit(SUPERUSER_DSN)
    netloc = parts.netloc
    if user is not None:
        netloc = f"{quote(user, safe='')}:{quote(password or '', safe='')}@{parts.hostname}:{parts.port}"
    path = f"/{dbname}" if dbname else parts.path
    return urlunsplit((parts.scheme, netloc, path, parts.query, parts.fragment))


def _redact(text: str, *secrets: str | None) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "<redacted>")
    return text


@pytest.fixture(autouse=True)
def only_the_test_database():
    for name, dsn in (("TEST_SUPERUSER_DATABASE_URL", SUPERUSER_DSN), ("AGENT_DATABASE_URL", AGENT_DSN)):
        if dsn is None:
            continue
        parts = urlsplit(dsn)
        if parts.hostname not in TEST_HOSTS or parts.port != TEST_PORT:
            pytest.fail(
                f"refusing to run: {name} must point at the local test database "
                f"on port {TEST_PORT}, not {parts.hostname}:{parts.port}"
            )


@pytest.fixture
async def scratch_db(only_the_test_database):
    """A fresh, empty database for one test; the roles are restored or dropped afterwards."""
    name = f"bootstrap_test_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(SUPERUSER_DSN)
    try:
        existed = {r["rolname"] for r in await admin.fetch("SELECT rolname FROM pg_roles WHERE rolname = ANY($1)", list(ROLES))}
        await admin.execute(f'CREATE DATABASE "{name}"')
        yield name

        present = {r["rolname"] for r in await admin.fetch("SELECT rolname FROM pg_roles WHERE rolname = ANY($1)", list(ROLES))}
        if present:
            scratch = await asyncpg.connect(_dsn(dbname=name))
            try:
                await scratch.execute("DROP OWNED BY " + ", ".join(sorted(present)))
            finally:
                await scratch.close()
        await admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')

        for role in present - existed:
            await admin.execute(f"DROP ROLE {role}")
        for role, pw in (("mcp_agent", _password(AGENT_DSN)), ("mcp_audit_writer", _password(AUDIT_DSN))):
            if role in existed and pw is not None:
                stmt = await admin.fetchval("SELECT format('ALTER ROLE %I PASSWORD %L', $1::text, $2::text)", role, pw)
                await admin.execute(stmt)
    finally:
        await admin.close()


def run_psql(dbname: str, script: str, **variables: str) -> subprocess.CompletedProcess[str]:
    args = [PSQL, "-X", _dsn(dbname=dbname)]
    for name, value in variables.items():
        args += ["-v", f"{name}={value}"]
    args += ["-f", str(SQL_DIR / script)]
    return subprocess.run(args, capture_output=True, text=True, timeout=60)


def bootstrap(dbname: str, agent_pw: str = AGENT_PW, audit_pw: str = AUDIT_PW) -> None:
    for script, variables in (
        ("audit_schema.sql", {}),
        ("bootstrap_roles.sql", {"agent_password": agent_pw, "audit_writer_password": audit_pw}),
    ):
        result = run_psql(dbname, script, **variables)
        output = _redact(result.stdout + result.stderr, agent_pw, audit_pw)
        assert result.returncode == 0, output
        assert "ERROR" not in result.stderr, output


async def mcp_roles() -> dict[str, str | None]:
    """Every mcp_ role and its password hash, to show a failed run changed nothing."""
    admin = await asyncpg.connect(SUPERUSER_DSN)
    try:
        rows = await admin.fetch("SELECT rolname, rolpassword FROM pg_authid WHERE rolname LIKE 'mcp\\_%'")
    finally:
        await admin.close()
    return {r["rolname"]: r["rolpassword"] for r in rows}


async def connect_as(dbname: str, user: str, password: str) -> None:
    # From the host, over TCP on 5434 -- never inside the container.
    conn = await asyncpg.connect(_dsn(user, password, dbname))
    try:
        assert await conn.fetchval("SELECT current_user") == user
    finally:
        await conn.close()


async def test_bootstrap_creates_roles(scratch_db):
    bootstrap(scratch_db)
    admin = await asyncpg.connect(SUPERUSER_DSN)
    try:
        rows = await admin.fetch(
            "SELECT rolname, rolcanlogin, rolsuper, rolcreaterole, rolcreatedb "
            "FROM pg_roles WHERE rolname = ANY($1)",
            list(ROLES),
        )
    finally:
        await admin.close()
    assert {r["rolname"] for r in rows} == set(ROLES)
    for r in rows:
        assert r["rolcanlogin"]
        assert not (r["rolsuper"] or r["rolcreaterole"] or r["rolcreatedb"])
    await connect_as(scratch_db, "mcp_agent", AGENT_PW)
    await connect_as(scratch_db, "mcp_audit_writer", AUDIT_PW)


async def test_wrong_password_is_refused(scratch_db):
    bootstrap(scratch_db)
    # Postgres gives the same error for a role that doesn't exist, so first
    # show the role is there and the right password works.
    await connect_as(scratch_db, "mcp_agent", AGENT_PW)
    with pytest.raises(asyncpg.InvalidPasswordError):
        await connect_as(scratch_db, "mcp_agent", "not the password")


async def test_password_with_single_quote(scratch_db):
    bootstrap(scratch_db, agent_pw=QUOTE_PW)
    await connect_as(scratch_db, "mcp_agent", QUOTE_PW)


async def test_rerun_with_changed_password(scratch_db):
    bootstrap(scratch_db, agent_pw="first pw")
    bootstrap(scratch_db, agent_pw="second pw")
    await connect_as(scratch_db, "mcp_agent", "second pw")
    with pytest.raises(asyncpg.InvalidPasswordError):
        await connect_as(scratch_db, "mcp_agent", "first pw")


async def test_stops_at_first_error(scratch_db):
    # No audit_schema.sql first, so the audit schema is missing and the
    # script hits an error part-way through. It must stop there and exit
    # non-zero, not carry on and report success -- and roll back, so no
    # role is left with only some of its grants.
    before = await mcp_roles()
    result = run_psql(scratch_db, "bootstrap_roles.sql", agent_password=AGENT_PW, audit_writer_password=AUDIT_PW)
    output = _redact(result.stdout + result.stderr, AGENT_PW, AUDIT_PW)
    assert result.returncode != 0, output
    assert result.stderr.count("ERROR:") == 1, output
    # Same roles with the same password hashes as before. On an empty
    # cluster that means no mcp_ roles at all.
    assert await mcp_roles() == before
    if not before:
        assert await mcp_roles() == {}


@pytest.mark.parametrize(
    "variables",
    [
        pytest.param({"agent_password": "should not be applied"}, id="audit-writer-missing"),
        pytest.param({"audit_writer_password": "should not be applied"}, id="agent-missing"),
        pytest.param({"agent_password": "", "audit_writer_password": "x"}, id="agent-empty"),
        pytest.param({"agent_password": "x", "audit_writer_password": ""}, id="audit-writer-empty"),
    ],
)
async def test_missing_or_empty_password_fails_loudly(scratch_db, variables):
    bootstrap(scratch_db)
    before = await mcp_roles()
    result = run_psql(scratch_db, "bootstrap_roles.sql", **variables)
    output = _redact(result.stdout + result.stderr, "should not be applied")
    assert result.returncode != 0, output
    assert "missing or empty" in result.stderr, output
    assert await mcp_roles() == before
    await connect_as(scratch_db, "mcp_agent", AGENT_PW)
