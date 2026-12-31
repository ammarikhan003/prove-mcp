# prove-mcp

Read-only MCP server over PostgreSQL. Every value carries its source table,
column and primary key. Current work: docs/plan.md. Design: DESIGN.md.
Wider project: docs/countersign-spec.md.

## Commands
- Install: `pip install -e ".[dev]"` inside `.venv`
- Fast tests, no database: `pytest`
- All tests: set `AGENT_DATABASE_URL`, `AUDIT_DATABASE_URL` and `TEST_SUPERUSER_DATABASE_URL`, then `pytest -rs`

## Rules
- One task from docs/plan.md at a time. Don't start the next one unasked.
- No raw SQL tool, and no tool that writes data.
- The agent's database role is SELECT-only. Never test as a superuser and call it proof.
- Stdio stays the default and must keep working.
- Never load or log personal data from PSC records beyond what a test needs.
- Business logic goes in query_engine.py. Tools in server.py stay thin wrappers.
- Check the installed `mcp` package before using an API. Many examples online are for 1.x.

## Gotchas
- The laptop runs Windows. PowerShell 5.1 has no `&&`, so use `;` or separate lines.
- Port 5433 is used by another project's Postgres. The test database uses 5434.
- psql does not fill in `:'variables'` inside `DO $$ ... $$` blocks.
- `.gitignore` skips all `*.json`. Add an exception for any JSON file that must be committed.
