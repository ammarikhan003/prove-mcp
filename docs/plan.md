# Plan

Stage 1: make this server usable by remote agents.

Work in order, one task per branch and per session. Tick a task only when
every "Done when" line has been shown to be true.

- [ ] 1.1 Fix database setup
- [ ] 1.2 Add CI and a licence
- [ ] 1.3 Add HTTP mode
- [ ] 1.4 Add token checks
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

## Log

Newest first: task, what changed, why, what's still open.
