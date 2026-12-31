# Plan

Stage 1: make this server usable by remote agents.

Work in order, one task per branch and per session. Tick a task only when
every "Done when" line has been shown to be true.

- [x] 1.1 Fix database setup
- [x] 1.2 Add CI and a licence
- [x] 1.3 Add HTTP mode
- [x] 1.4 Add token checks
- [ ] 1.5 Tie the audit log to the caller
- [ ] 1.6 One read-only role per schema
- [ ] 1.7 Package and release

## 1.1 Fix database setup

`sql/bootstrap_roles.sql` fails when run as the README says, because psql
doesn't fill in variables inside a `DO $$ ... $$` block. No roles are created.

Add a Compose file with PostgreSQL 16 on port 5434 for local testing. Fix the
script by using `\gexec` to create each role if it's missing, then a plain
`ALTER ROLE ... PASSWORD :'agent_password'`. Correct the README command.

Done when:
- the original failure has been reproduced and shown
- an empty database can be set up by following only the README
- the script can be run twice without an error
- a password containing a single quote works
- `pytest -rs` skips nothing when the database is running

## 1.2 Add CI and a licence

GitHub Actions with a real Postgres service, running on every push and pull
request.

Done when:
- CI sets the database up with the same scripts as the README
- CI fails if any database test is skipped
- a deliberately broken test makes CI fail (then revert it)
- a licence file is in the repo

## 1.3 Add HTTP mode

`main()` only runs stdio. Add `MCP_TRANSPORT=stdio|http` and serve
`streamable_http_app(json_response=True)`. Add `/healthz`. List the allowed
hosts in `TransportSecuritySettings` and leave the check on.

Until 1.4 is finished, HTTP mode must refuse to listen on anything but localhost.

Done when:
- stdio behaves as before with no settings changed
- a test client over HTTP lists 8 tools using protocol version 2026-07-28
- a request with an unknown Host header is refused
- a `query_id` created on one running copy can be read from a second copy
- a table with a composite primary key works, including the second page

## 1.4 Add token checks

HTTP mode only. This server checks tokens and never issues them. Verify the
signature, issuer, audience, expiry and the `provenance.read` scope. Tests use
their own signing key, so they need no outside service.

Done when:
- no token, an expired token, a wrong issuer and a wrong audience all give 401
- a valid token without the scope gives 403
- a valid token works
- HTTP mode won't start on a public address without auth settings
- no token appears in any log

## 1.5 Tie the audit log to the caller

Add `client_id` and `trace_id` to `audit.query_log`. `get_provenance` returns
only the caller's own queries.

Done when:
- one client can't read another client's `query_id`, and the error doesn't
  reveal that it exists
- stdio still works, with a fixed local client name
- an existing audit table can be upgraded without losing rows

## 1.6 One read-only role per schema

Let the bootstrap script create a read-only role for a named schema, so two
copies of the server can serve different data.

Done when:
- a role for schema A gets a Postgres permission error on schema B
- the privilege tests run against both roles

## 1.7 Package and release

Add a Dockerfile that runs as a non-root user, and add the server to the
Compose file.

Done when:
- `docker compose up` starts the database and the server from a fresh clone
- two copies behind one address can serve the same client in turn
- the image contains no secrets
- the README is accurate from top to bottom
- version 0.2.0 is tagged

## Found along the way

Problems noticed during a task that don't belong to it.

- (1.1) README "The read-only split" still says the role template is in
  `sql/audit_schema.sql`; it's in `sql/bootstrap_roles.sql`.
- (1.1) pytest-asyncio warns that `asyncio_default_fixture_loop_scope` is
  unset. Set it in `pyproject.toml` before a pytest-asyncio upgrade changes
  the default.
- (1.1) `tests/test_bootstrap_roles.py` takes about 15 s per test on Windows,
  mostly from creating a scratch database and starting `psql` each time.
  Fine for now; worth a look if CI time matters in 1.2.
- (1.1) Bootstrap passwords travel in the SQL text. If `log_statement` were
  set to `ddl` or `all`, they would appear in the server log. The default
  (`none`) is fine; worth a note in the production setup docs.
- (1.3) `get_row` and `query_related` probably can't look up a date,
  timestamp or similar key over MCP: JSON sends a string, and asyncpg won't
  accept a string for a date, so the caller would get `QUERY_FAILED`. Seen
  with asyncpg directly, not yet through the tools.
- (1.3) The slow bootstrap tests noted under 1.1 are slow because of
  `localhost`: on the Windows laptop each connection through it takes about
  2 s, against 0.02 s for `127.0.0.1`. With `127.0.0.1` in the test URLs
  those 9 tests take 5 s instead of 138 s. The README and `.env.example`
  still use `localhost`.
- (1.4) For stage 6: when an agent signs in to Microsoft Entra ID as itself,
  its token is expected to carry permissions in `roles`, not in a scope, so
  this server would answer 403. Not checked against Entra yet.
- (1.4) While the issuer's keys can't be fetched and the 5-minute cache has
  run out, each token waits up to 5 s for the fetch, one at a time. Requests
  could pile up during an outage at the issuer.

## Log

Newest first: task, what changed, why, what's still open.

### 1.4 Add token checks (2026-12-31)

**Changed.** With `MCP_AUTH_ISSUER`, `MCP_AUTH_JWKS_URL` and
`MCP_RESOURCE_URL` set, every HTTP request to `/mcp` needs a token.
`auth.py` checks it (signature, issuer, audience, expiry, client name) and
the SDK sends the 401 or 403. A public address is now allowed, but only with
those settings. `server.py` builds the server in `create_server()`. PyJWT is
now a direct dependency. New tests: `tests/test_auth.py`, with its own token
issuer in `tests/token_issuer.py`, and one real-process test in
`tests/test_http_integration.py`.

**Why this way.**
- Setting only part of the auth settings stops the server, so a typo can't
  quietly turn the checks off.
- `create_server()` exists because the SDK takes auth settings only when the
  server object is made.
- Only public-key algorithms are accepted. With HS256 allowed, anyone could
  sign a token using the issuer's public key as the secret.
- A token must name its client, because 1.5 records the caller.
- Refusals log the kind of error only, because messages can quote the token.
  Query strings are cut from uvicorn's access log, because a token sent as
  `?access_token=...` was logged there even though it was refused.

**Still open.**
- Localhost without auth settings still works without a token, with a
  warning in the log.
- The server speaks plain HTTP, so a public address needs an HTTPS proxy.
- No allowance for clock differences: if the issuer's clock is ahead, a
  brand new token can be refused for a moment.
- Tested only with our own signing keys, not with a real issuer.
- See "Found along the way".

### 1.3 Add HTTP mode (2026-12-31)

**Changed.** `MCP_TRANSPORT=http` serves MCP at `/mcp` on 127.0.0.1:8765,
plus `/healthz`. Stdio is still the default. `TransportConfig` in
`config.py` reads the new settings (`MCP_TRANSPORT`, `MCP_HTTP_HOST`,
`MCP_HTTP_PORT`, `MCP_ALLOWED_HOSTS`), and `main()` in `server.py` picks the
transport. New tests: `tests/test_http_transport.py` (no database) and
`tests/test_http_integration.py` (real processes and Postgres, needs
`AUDIT_DATABASE_URL`).

**Why this way.**
- Any address but localhost stops the server before it opens a port or a
  database connection, because there are no token checks yet.
- `stateless_http=True` wasn't in the task text. Without it, clients older
  than protocol 2026-07-28 get a session held in one copy's memory, which
  would break when 1.7 puts two copies behind one address.
- Stdio mode doesn't read the HTTP settings, so a bad one can't break it.
- Port 8765, because 8000 and 8080 are in use on the dev laptop.

**Still open.**
- `/healthz` isn't covered by the SDK's Host check and doesn't query the
  database. It returns a fixed word only.
- 1.4 has to relax the localhost rule once auth settings are present.
- Composite foreign keys are still untested.
- See "Found along the way".

### 1.2 Add CI and a licence (2026-12-30)

**Changed.** `.github/workflows/ci.yml` runs on every push and pull
request. It starts a Postgres 16 service on 5434, runs the README's two
setup `psql` commands, then runs `pytest -rs`. `tests/require_no_skips.py`
makes any skipped test fail the run when `REQUIRE_NO_SKIPS=1`, which CI
sets; it is covered by `tests/test_require_no_skips.py` (pytester, so
`-p pytester` is now in `addopts`). New `LICENSE` (MIT). `pyproject.toml`
now has `license`/`license-files` and needs setuptools >= 77. The README
gained a CI badge, a `REQUIRE_NO_SKIPS` note and a licence section.

**Why this way.**
- Database tests skip themselves when env vars are missing. That's right
  on a laptop, but in CI it would mean a green run that never touched
  Postgres. A pytest hook is the smallest way to turn skips into failures,
  and it's testable without a database.
- The service uses port 5434 because the bootstrap tests refuse any other
  port.
- The red checks ran on a throwaway branch (`ci-red-check`), since
  deleted, so no broken commit is in history: run 52711465167 (broken
  test) and run 52712249726 (`AGENT_DATABASE_URL` removed, so 5 tests
  skipped). Green run on this branch: 52707701042.

**Still open.**
- CI tests one Python version (3.11) and one Postgres version (16).
- GitHub job logs need a login to read; the skip-failure message was
  reproduced locally, not quoted from the GitHub log.
- `main` has no branch protection, so a red CI doesn't block a merge.

### 1.1 Fix database setup (2026-12-30)

**Changed.** `sql/bootstrap_roles.sql` now creates each role with `\gexec`
only if it's missing, then sets the password with a plain
`ALTER ROLE ... PASSWORD :'var'`. The whole script runs inside
`BEGIN; ... COMMIT;` with `ON_ERROR_STOP on`. A missing or empty password
raises a real SQL error. New files: `compose.yaml` (Postgres 16 on
127.0.0.1:5434) and `tests/test_bootstrap_roles.py` (9 tests). The README
setup command no longer has the inner quotes and gained a PowerShell
block. `.env.example` and the privilege test's docstring now point at
5434.

**Why this way.**
- psql never fills in variables inside dollar quotes, so the `DO` blocks
  couldn't work.
- The old script also failed silently: psql carried on after errors and
  exited 0. `ON_ERROR_STOP` plus a transaction turns that into "all or
  nothing, non-zero exit".
- `\quit` exits 0, so a missing password raises an error instead. An
  empty password would clear the role's password, so it counts as
  missing.
- The tests connect from the host, because local connections inside the
  container are trusted. A wrong-password check proves the password is
  really tested. Each test uses its own scratch database, and the tests
  refuse any target but localhost:5434.

**Still open.**
- Role names are fixed (`mcp_agent`, `mcp_audit_writer`), so the tests
  share cluster-wide roles and restore their passwords afterwards.
  Configurable names belong to 1.6.
- Windows PowerShell 5.1 can't reliably pass a password with quotes to
  psql (documented).
- See "Found along the way".
