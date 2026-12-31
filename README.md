# prove-mcp

[![CI](https://github.com/ammarikhan003/prove-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/ammarikhan003/prove-mcp/actions/workflows/ci.yml)

An MCP server that exposes a PostgreSQL database as structured, read-only
tools for an LLM agent, with per-cell provenance: every value the agent
sees can be traced back to a source table, column, and row primary key.

See [`DESIGN.md`](DESIGN.md) for the tool surface, the schemas, the
provenance model, and the design decisions (including the ones left open
on purpose).

## The read-only split

**"Read-only" describes what the agent's database connection can do, not
a promise that this server never writes to Postgres.**

The agent's connection (`AGENT_DATABASE_URL`) is read-only enforced at the
session level (`SET default_transaction_read_only = on`, set on every
connection the moment it's created) in addition to whatever the
underlying Postgres role's own grants are. It cannot `INSERT`, `UPDATE`,
`DELETE`, or run DDL -- against data tables or anything else.

Separately, this server maintains a provenance audit trail
(`audit.query_log`) recording what `query_rows`/`query_related`/
`aggregate_rows` calls did, so a later `get_provenance(query_id)` call can
retrieve the exact filters/sort/snapshot-time behind a past result. Those
audit rows are real writes to a real Postgres table -- and they go through
a **second, separate connection pool** (`AUDIT_DATABASE_URL`), authenticated
as a different role, scoped by grant to the `audit` schema only (see
[`sql/audit_schema.sql`](sql/audit_schema.sql) for the role template). The
agent has no tool that lets it write to this pool directly; every row in
it is a side effect the *server* produces when serving a read.

Two independent guarantees, not one:

- The agent cannot mutate application data. (`AGENT_DATABASE_URL`'s role:
  `SELECT` only, plus session-level `read_only` as a second layer.)
- The server's own bookkeeping writes cannot reach application data
  either, and the agent cannot trigger arbitrary writes through that path.
  (`AUDIT_DATABASE_URL`'s role: `audit` schema only.)

In local development it's fine to point both DSNs at the same database
(even the same role) for convenience -- `AUDIT_DATABASE_URL` falls back to
`AGENT_DATABASE_URL` if unset. Don't do that in production; use the two
roles from `sql/audit_schema.sql`.

## Setup

```bash
python -m venv .venv
.venv/Scripts/activate   # or: source .venv/bin/activate
pip install -e ".[dev]"
```

**Bootstrap the database and roles once, as a superuser, before starting
the app.** This is not optional hardening -- the app cannot create
Postgres roles for itself, so without this step there is no `mcp_agent` /
`mcp_audit_writer` to point the app's own connection strings at, and
you'd end up (as this repo's own dev setup briefly did) pointing both
pools at a superuser instead:

For local development, `compose.yaml` runs PostgreSQL 16 on port 5434
(5433 is often taken), with database `prove` and superuser
`postgres` / `postgres`. It needs Docker and, on the host, `psql`:

```bash
docker compose up -d --wait
SUPERUSER_DATABASE_URL="postgresql://postgres:postgres@localhost:5434/prove"
```

Against your own server, set `SUPERUSER_DATABASE_URL` to a superuser
connection to the target database instead.

```bash
# 1. Schema + audit table (idempotent -- safe to re-run)
psql "$SUPERUSER_DATABASE_URL" -f sql/audit_schema.sql

# 2. The two roles the app authenticates as, with exactly the grants each
#    needs (also idempotent -- safe to re-run, e.g. to rotate a password)
psql "$SUPERUSER_DATABASE_URL" \
  -v agent_password='<agent password>' \
  -v audit_writer_password='<audit writer password>' \
  -f sql/bootstrap_roles.sql
```

The quotes around each password are only shell quoting. Don't add a
second, inner pair (older versions of this README said
`"'<password>'"`): the script now quotes the value itself, so inner quotes
would become part of the password. A password containing a quote or a
space is fine.

Step 2 is all or nothing. It stops at the first error, exits non-zero and
rolls back, so a failure leaves no half-configured roles. A missing or
empty password is an error.

The same steps in PowerShell (on Windows, without `&&`):

```powershell
docker compose up -d --wait
$env:SUPERUSER_DATABASE_URL = "postgresql://postgres:postgres@localhost:5434/prove"
psql $env:SUPERUSER_DATABASE_URL -f sql/audit_schema.sql
psql $env:SUPERUSER_DATABASE_URL -v agent_password=<agent password> -v audit_writer_password=<audit writer password> -f sql/bootstrap_roles.sql
```

Windows PowerShell 5.1 mangles quotes inside arguments passed to programs
like `psql`, so in PowerShell pick passwords without quotes or spaces, or
use bash.

Then set environment variables using the *same* passwords (see
[`.env.example`](.env.example)):

```bash
export AGENT_DATABASE_URL="postgresql://mcp_agent:<agent password>@localhost:5434/prove"
export AUDIT_DATABASE_URL="postgresql://mcp_audit_writer:<audit writer password>@localhost:5434/prove"
export ALLOWED_SCHEMAS="public"
export AUDIT_AUTO_MIGRATE="false"   # mcp_audit_writer has no CREATE -- step 1 already did this
```

A password containing characters such as `@`, `:`, `/` or a space must be
percent-encoded in these URLs (a space is `%20`).

Run the server (stdio transport, for use from an MCP client / agent
harness):

```bash
python -m prove_mcp.server
```

### HTTP mode

```bash
MCP_TRANSPORT=http python -m prove_mcp.server
```

In PowerShell, set `$env:MCP_TRANSPORT = "http"` first. The server then
answers MCP requests at `http://127.0.0.1:8765/mcp` (streamable HTTP, JSON
responses) and keeps no per-client state in memory, so any running copy can
answer any request.

**Without token checks, HTTP mode only listens on localhost.** Any other
`MCP_HTTP_HOST` stops the server at startup. Anything running on the same
machine can still connect, and the server logs a warning about that.

On `/mcp`, a request whose `Host` header isn't in `MCP_ALLOWED_HOSTS` gets a
421, and a request from a web page (one with an `Origin` header) gets a 403.
`MCP_ALLOWED_HOSTS` doesn't change which address the server listens on.

`GET /healthz` returns `{"status": "ok"}` once startup has finished. It
doesn't check the `Host` header or a token, or query the database, so it shows that the
process is answering, not that Postgres is still up.

### Token checks (HTTP mode)

The server checks access tokens but never issues them: they come from an
OAuth issuer you already have. Set all three of these to turn the checks on:

```bash
export MCP_AUTH_ISSUER="https://issuer.example"            # exactly as in the token's `iss`
export MCP_AUTH_JWKS_URL="https://issuer.example/keys"     # the issuer's public keys
export MCP_RESOURCE_URL="https://data.example/mcp"         # this server's address, as clients see it
```

Every request to `/mcp`, from localhost too, then needs an
`Authorization: Bearer <token>` header. The token must be a JWT that:

- is signed with one of the issuer's keys, using RS256, PS256 or ES256
- has exactly this issuer, and this server as an audience
- has an expiry that hasn't passed
- names the calling program in `client_id`, `azp` or `appid`
- has the `provenance.read` scope, in `scope` or `scp`

A request without the scope gets a 403. Any other failure gets a 401, and the
log gives the kind of failure but never the token. If the issuer's keys can't
be fetched, tokens are refused. Permissions in a `roles` claim don't count.

Setting only some of the three stops the server at startup, and so does a
URL that isn't `https` (except on localhost).

**The server itself speaks plain HTTP.** On a public address, put a proxy
that handles HTTPS in front of it; otherwise tokens can be read on the way.

`/healthz` and `/.well-known/oauth-protected-resource/mcp`, which tells
clients who the issuer is, need no token.

## Configuration

All via environment variables (`config.py` is the source of truth):

| Variable | Default | Notes |
|---|---|---|
| `AGENT_DATABASE_URL` | *(required)* | Read-only role, data schemas |
| `AUDIT_DATABASE_URL` | falls back to `AGENT_DATABASE_URL` | Audit-writer role, `audit` schema only |
| `ALLOWED_SCHEMAS` | `public` | Comma-separated; anything else is invisible |
| `STATEMENT_TIMEOUT_MS` | `5000` | Enforced by Postgres itself (`SET statement_timeout`), not client-side |
| `IDLE_IN_TRANSACTION_TIMEOUT_MS` | `30000` | Defensive; kills a wedged idle-in-transaction session |
| `DEFAULT_PAGE_SIZE` / `MAX_PAGE_SIZE` | `50` / `500` | Requested `limit` is silently clamped to the max, not rejected |
| `MAX_RESPONSE_BYTES` | `200000` | Independent second cap; whichever limit is hit first wins |
| `AUDIT_RETENTION_DAYS` | `7` | Background cleanup task deletes older `audit.query_log` rows |
| `AUDIT_CLEANUP_INTERVAL_SECONDS` | `3600` | How often the cleanup task runs |
| `AUDIT_AUTO_MIGRATE` | `true` | Runs `sql/audit_schema.sql`'s DDL at startup; set `false` in production and run it as a migration instead |
| `SCHEMA_CACHE_TTL_SECONDS` | `60` | How long `list_tables`/`describe_table` results are cached before re-introspecting |
| `MCP_TRANSPORT` | `stdio` | `stdio` or `http`; the settings below only apply to `http` |
| `MCP_HTTP_HOST` | `127.0.0.1` | Must be `127.0.0.1`, `localhost` or `::1` unless token checks are on |
| `MCP_HTTP_PORT` | `8765` | |
| `MCP_ALLOWED_HOSTS` | the localhost names with `MCP_HTTP_PORT`, plus the host in `MCP_RESOURCE_URL` | Comma-separated `Host` values accepted on `/mcp`; replaces the default |
| `MCP_AUTH_ISSUER` | *(unset: no token checks)* | Token issuer, compared exactly |
| `MCP_AUTH_JWKS_URL` | *(unset)* | Where the issuer publishes its public keys |
| `MCP_RESOURCE_URL` | *(unset)* | This server's public `/mcp` URL |
| `MCP_AUTH_AUDIENCE` | `MCP_RESOURCE_URL` | Set it if the issuer writes something else in `aud` |

## Testing

```bash
pytest
```

Most of the suite is pure logic that doesn't need a database: identifier
quoting, filter/predicate construction, keyset cursor encode/decode and
the mixed-direction predicate builder, an import-time smoke test that
all 8 tools register with valid JSON Schema, and HTTP mode's settings,
request checks and token checks. `pytest` alone runs these (133 tests) and
skips the rest cleanly if no database is configured. The token tests
(`tests/test_auth.py`) make their own signing keys and serve them on
localhost, so they need no outside service.

`tests/test_agent_role_privileges.py` is a real integration test, not an
ad hoc script: connecting as `mcp_agent`, it asserts that INSERT, UPDATE,
DELETE, and CREATE TABLE all fail with `InsufficientPrivilegeError`
specifically (a real Postgres privilege check), not
`ReadOnlySQLTransactionError` (which would mean the *session flag* was
doing all the work and the role's own grants were never actually tested).
It's skipped unless `AGENT_DATABASE_URL` and `TEST_SUPERUSER_DATABASE_URL`
(privileged, used only to create/drop a scratch table) are both set -- see
the file's docstring for the exact invocation.

`tests/test_bootstrap_roles.py` runs the real `psql` against the real
setup scripts. It checks that the roles are created, that the script can
be re-run with a new password (the old one then fails), that a password
with a quote works and a wrong one is refused, and that a failure or a
missing/empty password exits non-zero and changes nothing. Passwords are
checked by connecting from the host, because inside the container
Postgres trusts local connections. Each test uses its own scratch
database and drops it afterwards. These tests refuse to run against
anything but `localhost:5434`.

`tests/test_http_integration.py` starts real server processes as
`mcp_agent` and `mcp_audit_writer`. It checks that a `query_id` created on
one copy can be read from another, that a table with a composite primary key
pages correctly over HTTP, that tokens are checked and never appear in the
server's log, that stdio still works, and that a public address without
token checks is refused. It needs `AUDIT_DATABASE_URL` too, also refuses anything but
`localhost:5434`, and can't run at the same time as the bootstrap tests,
which temporarily change the roles' passwords.

To run everything against the Compose database after following "Setup":

```bash
export TEST_SUPERUSER_DATABASE_URL="postgresql://postgres:postgres@localhost:5434/prove"
export AGENT_DATABASE_URL="postgresql://mcp_agent:<agent password>@localhost:5434/prove"
export AUDIT_DATABASE_URL="postgresql://mcp_audit_writer:<audit writer password>@localhost:5434/prove"
pytest -rs   # nothing should be skipped
```

Set `REQUIRE_NO_SKIPS=1` to make any skipped test fail the run. CI
(`.github/workflows/ci.yml`) does this on every push and pull request,
against a Postgres 16 service set up with the same `psql` commands as
"Setup" above.

`TEST_SUPERUSER_DATABASE_URL` must connect as the same superuser that ran
step 2. The privilege test's scratch table only becomes readable by
`mcp_agent` through that superuser's `ALTER DEFAULT PRIVILEGES`.

Beyond the committed suite, this has also been run end-to-end against a
live PostgreSQL instance loaded with real data, under the actual
`mcp_agent` / `mcp_audit_writer` roles -- see "Data quality findings"
below for what that surfaced, including whether anything behaved
differently under real grants than under a superuser. What still hasn't
been exercised against real data: a **composite** primary key (covered only
by a small test table) or a **composite** foreign key (not covered at all),
because Companies House's schema only has single-column keys; and
column-level masking (`transform`, not implemented in v1 -- see "Known v1 limitations").

## Data quality findings (from loading real data)

Per the design decision to validate against something genuinely messy
rather than a synthetic test schema, this was loaded against the UK
Companies House **Free Company Data Product** (`companies` -- 5,689,367
rows, real single-column PK, real column names kept as published,
including dots like `"RegAddress.AddressLine1"`) plus a subset of the
**Persons with Significant Control (PSC) snapshot** (`psc_records` --
2,000,000 rows, genuinely no primary key, real FK back to `companies`).

**This validation run was executed as `mcp_agent` / `mcp_audit_writer`
(the real, least-privilege roles from `sql/bootstrap_roles.sql`), not a
superuser.** An earlier pass had (incorrectly) used a superuser
connection for both pools; every result below is from a full rerun under
the actual roles the app is documented to use, specifically to check
whether anything behaves differently under real grants than it did under
a superuser.

**It didn't.** Every tool call -- `list_tables`, `describe_table` on both
tables, `count_rows` on both tables, `query_rows` with filters/sort/
pagination/cursor, `get_row`, `get_provenance`, `aggregate_rows`, and the
no-PK-table refusals below -- produced byte-identical results (row
counts, row contents, error codes and messages) under `mcp_agent` /
`mcp_audit_writer` as under the superuser. No `InsufficientPrivilegeError`
or any other privilege-related failure appeared anywhere. This isn't a
coincidental match: every read this server issues is covered by the
schema-wide `SELECT` grant (`GRANT SELECT ON ALL TABLES IN SCHEMA public`),
and the introspection queries in `introspection.py` read `pg_catalog`
directly rather than `information_schema` views, whose per-row ACL
filtering can behave differently depending on the querying role's data
privileges -- `pg_catalog`'s object-structure tables (`pg_class`,
`pg_attribute`, `pg_constraint`, `pg_namespace`, `pg_index`) don't apply
that filtering, so `list_tables`/`describe_table` see the same schema
regardless of which non-superuser role asks. Worth knowing as a boundary
of this claim: it would *not* necessarily hold if this server used
`information_schema` for introspection, or if a future data schema
relied on row-level security (which does depend on the querying role).

Confirmed under these real roles: `list_tables` flags the no-PK table
with the reason why; `query_rows`/`get_row`/`query_related` all correctly
refuse it, including `query_related` refusing specifically because the
*target* side lacks a PK; `count_rows`/`aggregate_rows` work on it
regardless, since neither needs a `row_ref`.

Three things this dataset surfaced that a synthetic schema wouldn't have
(data-content findings -- unaffected by which role queries the data):

- **~50% of the no-PK table's rows don't join to the PK table.**
  1,002,906 of 2,000,000 `psc_records` rows reference a `company_number`
  that isn't in `companies`. Not a loading bug -- `companies`'s
  `CompanyStatus` breakdown has no `"Dissolved"` value at all, so the free
  Basic Company Data export appears to only include live/active-ish
  companies, while the PSC snapshot retains historical filings for
  companies that have since been dissolved and dropped out of that
  export. The FK between the two loaded tables was declared `NOT VALID`
  (real, introspectable, enforced going forward; not retroactively
  checked against the ~50% of pre-existing rows that predate it) so the
  load didn't have to either reject those rows or fabricate integrity
  that the source data doesn't actually have. This is exactly the
  FK-orphan scenario `DESIGN.md`'s "Behavior on an unknown column" /
  no-PK-table discussion was written for -- good to know it isn't
  hypothetical.
- **`LIKE` is case-sensitive; real free-text names aren't uniformly
  cased.** `name LIKE '%SMITH%'` returns 0 rows against 16,322 real
  matches (confirmed again in this rerun), because PSC names are stored
  in mixed case (e.g. "Mr John Smith"). `name ILIKE '%smith%'` returns
  the full 16,322 -- confirmed working correctly under `mcp_agent` in
  this same rerun. Added as a `Filter` op (`models.py`, `filters.py`) --
  plain Postgres `ILIKE`, parameterized the same way as `like`. See
  `DESIGN.md` for the full note.
- **The dataset needs a UTF8 database.** Company names include genuine
  non-Latin1 characters (e.g. Turkish "Ğ" in an internationally-named
  business). The Postgres instance used for this test had been
  initialized with `WIN1252` / `English_United Kingdom.1252` (a Windows
  `initdb` default) across *every* database including `template0`, which
  rejected the load until the target database was recreated with
  `ENCODING 'UTF8' TEMPLATE template0 LC_COLLATE 'C' LC_CTYPE 'C'`. Not a
  server.py concern -- just a real trap if you provision a fresh Postgres
  instance on Windows for this.

(The load itself -- downloading the two Companies House exports, flattening
PSC's JSON into columns, and `COPY`-ing both into Postgres -- was done with
an ad hoc script for this validation pass, not something committed to this
repo.)

## Known v1 limitations

- **No masking implemented.** The `transform` field described in
  `DESIGN.md` (masking status: `null`/`"masked"`/`"truncated"`) has no
  backing configuration yet and is omitted from every response rather than
  always returned `null`. Adding column-level masking is additive: define
  a sensitivity config, and reintroduce `transform` only on the cells it
  applies to.
- **`query_related` returns all target-table columns** -- there's no
  `columns` parameter on it (matches the schema in `DESIGN.md`).
- **Keyset pagination doesn't special-case NULLs** in a sort column (see
  the docstring in `pagination.py`). Fine for the default primary-key sort
  (PK columns are `NOT NULL`); worth tightening if arbitrary nullable sort
  columns turn out to matter.
- **`Decimal` values are returned as JSON floats**, not strings -- a
  deliberate ergonomics tradeoff (see `serialization.py`). Anything
  precision-sensitive should go through `aggregate_rows`, which computes
  in Postgres rather than relying on client-side float math.
- **`list_tables` does one `describe_table`-equivalent introspection per
  table** (to backfill each table's primary key / provenance-limited flag),
  so the first call after the schema cache expires costs N round trips of
  small pg_catalog queries for N tables. Fine for schemas with tens of
  tables; would be worth batching into a single query if this is fronting
  a schema with hundreds+.

## Licence

MIT -- see [`LICENSE`](LICENSE).

