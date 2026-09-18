# Design: Provenance-Tracking MCP Database Server

An MCP server that exposes a PostgreSQL database as queryable tools for an LLM
agent, so the agent can interrogate data directly instead of working from a
summary — and can always answer "where did this value come from" with
table, column, row, and (when applicable) masking status.

Locked-in constraints from the initial design pass:

- Structured tools only — no raw SQL passthrough.
- Per-cell provenance — every scalar the agent sees is attributable to a
  source table, column, and row primary key.
- Read-only for the agent — this server never lets the agent mutate data
  (see "The read-only split" below for what that does and doesn't mean).
- PostgreSQL.

---

## Tool surface

### `list_tables`
**Why it exists:** entry point for discovery — the agent needs to know what's
queryable before it can ask for anything.
```
in:  { schema_filter?: string, name_contains?: string }
out: { tables: [{ table, kind: "table"|"view", description?: string,
                   approx_row_count: int,
                   primary_key: string[] | null,
                   provenance_note?: string }] }
```
`primary_key: null` flags tables that can't support row-level provenance
(no stable key) — surfaced here so the agent doesn't build on one without
knowing.

### `describe_table`
**Why it exists:** column types, keys, and relationship names — required
before filtering or joining on a table the agent hasn't inspected yet.
```
in:  { table: string }
out: { table, columns: [{ name, data_type, nullable, is_primary_key,
                           is_foreign_key, references?, description? }],
       primary_key: string[],
       relationships: [{ name, type: "many_to_one"|"one_to_many",
                          via_column, target_table, target_column? }] }
```

### `count_rows`
**Why it exists:** lets the agent size a query (or answer a "how many"
question) without pulling rows into context just to count them.
```
in:  { table: string, filters?: Filter[] }
out: { table, filters_applied, count: int, as_of: timestamp }
```

### `get_row`
**Why it exists:** the most precise single-record read when the agent
already knows the primary key — no filter ambiguity, cleanest provenance.
```
in:  { table: string, primary_key: object, columns?: string[] }
out: { table, row: object, row_ref: { table, primary_key },
       columns: [{ name, source_table, source_column }], fetched_at }
```

### `query_rows`
**Why it exists:** the workhorse — filter, sort, and page through one
table.
```
in:  { table: string, columns?: string[], filters?: Filter[],
       sort?: SortSpec[], limit?: int, cursor?: string }
out: { table, columns: [{ name, source_table, source_column, data_type }],
       rows: [{ values: object, row_ref, cell_overrides?: object }],
       next_cursor: string | null, truncated: bool, fetched_at,
       query_id: string }
```
`Filter = { column, op: "="|"!="|">"|">="|"<"|"<="|"in"|"like"|"ilike"|"is_null"|"is_not_null", value? }`
`SortSpec = { column, direction: "asc"|"desc" }`

### `query_related`
**Why it exists:** the join primitive. Instead of arbitrary multi-table
SQL, the agent follows one named foreign-key relationship at a time, so
every returned row still traces to exactly one physical source row.
```
in:  { from_table: string, from_primary_key: object, relationship: string,
       filters?: Filter[], sort?: SortSpec[], limit?: int, cursor?: string }
out: same shape as query_rows, plus each row's provenance records
     via: { from_table, from_primary_key, relationship }
```

### `aggregate_rows`
**Why it exists:** grouped counts/sums/etc. computed in the database, not
by the agent summing fetched rows — cheaper, and honest about the fact
that an aggregate's provenance is a filtered row set, not one primary key.
```
in:  { table: string, group_by?: string[],
       aggregates: [{ fn: "count"|"sum"|"avg"|"min"|"max", column?, alias }],
       filters?: Filter[], sort?: SortSpec[], limit?: int }
out: { rows: [{ group: object, aggregates: { alias: { value, fn,
       over_column, contributing_row_count } } }],
       provenance: { query_id, filters_applied, as_of } }
```

### `get_provenance`
**Why it exists:** on-demand forensic detail for a specific past call —
exact filters/sort used, snapshot time, contributing row count — without
inlining that detail into every ordinary response.
```
in:  { query_id: string }
out: { tool_name, table(s), filters, sort, columns, limit, row_count_returned,
       contributing_row_count?, as_of, created_at }
```

---

## Provenance model

- **Column-level by default.** A `query_rows` response describes each
  column's `source_table`/`source_column` once, in `columns[]`, rather than
  repeating it per row.
- **`row_ref` gives row identity.** Column provenance + `row_ref` (primary
  key) together give per-cell attribution without per-cell repetition.
- **`cell_overrides` only on deviation.** If one row's value doesn't match
  its column's default provenance (e.g. `query_related` pulling a column
  from a different table on that hop), it's called out per-row instead of
  changing the shared default.
- **`query_id` is the audit handle**, not inline detail — see `get_provenance`
  and "query_id persistence" below.
- **`transform` is masking-status only** — see "transform" below. It is not
  a general place to record type casts or serialization details; those are
  just normal wire-format concerns and aren't disclosed as "transformations."

---

## Decisions left open (options, not chosen here)

These are the places a reasonable implementer could go multiple ways.
Documented so the choice is visible, not buried in code.

### 1. How schema introspection is exposed
- **A.** Two tools (`list_tables` cheap/summary, `describe_table` detailed) — what's specified above.
- **B.** One tool that always returns full detail for all tables (simpler surface, front-loads token cost for large schemas).
- **C.** Schema exposed as MCP *resources* (e.g. `schema://public/orders`) rather than tool calls, with tools only for data access.
- **D.** Schema baked into each tool's description text at server-start (works for small, static schemas; breaks down as schema size or churn grows).

### 2. Whether the agent writes SQL or fills parameterized templates
- **A.** No SQL at all — structured tool parameters only (what's specified above).
- **B.** A single constrained `run_sql` tool: read-only, single `SELECT`, no cross-schema joins, parsed/validated before execution.
- **C.** Hybrid — structured tools for the common path, a constrained SQL tool for ad-hoc analysis, both routed through the same provenance/audit layer.
- **D.** Full passthrough SQL (rejected earlier in this design for provenance and injection reasons; listed for completeness).

### 3. Row limits
- **A.** Fixed default + hard max (e.g. 50 default / 500 max) enforced server-side regardless of what the agent requests.
- **B.** Agent-configurable ceiling per deployment (env var), same for every table.
- **C.** Per-table limits (a wide, rarely-queried table gets a smaller default than a narrow one).
- **D.** No row cap, only a response-byte/token budget that triggers truncation whenever it's hit.

### 4. How injection is prevented
- **A.** Values always bound as query parameters (`$1, $2, …`); identifiers (table/column names) validated against a live-introspected allowlist, then quoted with `quote_ident`-equivalent escaping before interpolation.
- **B.** Same as A, but the identifier allowlist is a static config file reviewed by a human, not derived from live introspection (slower to update, but immune to a compromised introspection query).
- **C.** An ORM/query-builder layer (e.g. SQLAlchemy Core) generates all SQL, so no hand-built string ever reaches the driver.
- **D.** A restrictive database role (SELECT-only, specific schemas) as the *only* line of defense, with looser application-level validation — relies entirely on Postgres privileges rather than app-level checks.

*(These aren't mutually exclusive — A+D together is defense in depth, not a choice between them.)*

### 5. What provenance metadata rides along with results
- **A.** Column-level default + row_ref + per-cell overrides only on deviation (what's specified above) — compact, still fully attributable.
- **B.** Full per-cell metadata on every value, no column-level default — maximally explicit, most expensive in tokens.
- **C.** Row-level only (table + primary key per row), no column-level source detail — cheapest, loses the ability to distinguish a joined column's origin from the anchor table's.
- **D.** Nothing inline; all provenance lives behind `get_provenance` and results carry only a `query_id` — smallest responses, but every provenance question costs a second round trip.

### 6. Behavior on an unknown column
- **A.** Reject immediately with `COLUMN_NOT_FOUND` (+ fuzzy-match hint if a close name exists) — what's specified above for v1.
- **B.** Silently drop the unknown column/filter and proceed with the rest — more forgiving, but can make the agent believe a filter was applied when it wasn't.
- **C.** Reject only for filters/sort (correctness-critical); silently drop unknown requested output columns (cosmetic).
- **D.** Warn but proceed — include an `warnings: []` field in the response alongside the (partial) result, so the agent sees both the data and the problem in one round trip.

---

## Locked-in changes (this revision)

### `query_id` persistence: audit schema, not in-memory

`query_id` records move from an in-memory/short-lived log to a real
Postgres table: `audit.query_log`, in a dedicated `audit` schema, with a
7-day retention policy (background cleanup job, configurable).

**The read-only split.** The agent's database connection is genuinely
read-only — enforced at the session level (`SET default_transaction_read_only
= on`) in addition to whatever Postgres role grants are configured. That
connection cannot write `audit.query_log` or anything else. Persisting
query provenance is done by the *server*, through a second, narrow
connection pool whose only privileges are `SELECT`/`INSERT`/`DELETE` on
`audit.query_log` (`SELECT` for `get_provenance` reading a record back,
`DELETE` only for the retention cleanup job). The agent never touches
this pool and has no tool that can trigger arbitrary writes through it — it
only ever causes a row to be written as a side effect of a read tool call.

This is documented explicitly (see README) because "read-only" is easy to
misread as "the server never writes anything." It means the *agent* can't
mutate data. The server still writes its own audit trail, through a
separate, narrowly-scoped path, specifically so that guarantee about the
agent doesn't get quietly violated by the audit feature itself.

### `transform`: masking status only

`transform` is no longer a general-purpose "what happened to this value on
the way out" field. It's restricted to reporting masking:

- `null` — value returned as-is, unmasked.
- `"masked"` — value was redacted (e.g. partially hidden PII) before being
  returned.
- `"truncated"` — value was shortened (e.g. a long text column capped at
  N characters) before being returned.

No other transformation (type coercion, timestamp serialization, casing)
is reported through this field — those are wire-format concerns, not
disclosures the agent needs.

**Consequence for v1:** this implementation ships with no column-sensitivity
configuration (no masking rules defined yet), so there is nothing for
`transform` to report. Per the instruction to not "always return null," the
field is **omitted from the schema and responses entirely** in v1, rather
than present-but-always-null. Adding masking later is additive: introduce a
sensitivity/masking config, and reintroduce `transform` (with real `"masked"`
/`"truncated"` values) only on the cells it applies to.

---

## Implementation choices for v1

Picking one option from each "left open" section above, to build something
concrete. These are choices, not new constraints — revisit any of them
independently of the others.

1. **Schema introspection:** Option 1A — `list_tables` + `describe_table`,
   backed by live introspection of `information_schema` / `pg_catalog`,
   restricted to an allowlisted set of schemas (config, not agent-supplied).
2. **SQL construction:** Option 2A — no SQL from the agent; every tool takes
   structured parameters only.
3. **Row limits:** Option 3A — fixed default (50) / hard max (500) per call,
   plus a response-byte budget (Option 3D) as a second, independent cap —
   whichever limit is hit first wins and `truncated: true` is set.
4. **Injection prevention:** Option 4A — parameterized values via asyncpg
   (`$1, $2, …`), identifiers validated against a live-introspected
   allowlist and explicitly quoted; reinforced with Option 4D (the agent's
   Postgres role should be granted `SELECT` only, as a second, independent
   layer — see README).
5. **Provenance metadata shape:** Option 5A — column-level default +
   `row_ref` + `cell_overrides` on deviation.
6. **Unknown column:** Option 6A — reject with `COLUMN_NOT_FOUND` and a
   fuzzy-match `hint` when a close name exists.

## Validated against real data

Loaded against the UK Companies House Free Company Data Product
(`companies`, 5.69M rows, real PK) plus a subset of the PSC snapshot
(`psc_records`, 2M rows, genuinely no primary key, real FK back to
`companies`). This confirmed the intended behavior end-to-end: `list_tables`
flags the no-PK table and the reason why; `query_rows`/`get_row`/
`query_related` all correctly refuse it (`query_related` specifically
refuses when the *target* side lacks a PK, not just the source); `count_rows`
and `aggregate_rows` work on it regardless, since neither needs a `row_ref`.
It also surfaced two real things the design hadn't hit yet:

- A ~50% FK orphan rate between the two real Companies House products (the
  free company export appears to exclude dissolved companies; the PSC
  snapshot retains historical filings for them) — handled by declaring the
  FK `NOT VALID` rather than rejecting the load, so it's still a real,
  introspectable constraint. Not a design change, just evidence the
  no-PK-table and FK-mismatch scenarios in this doc aren't hypothetical.
- `like` is case-sensitive in Postgres, and real PSC names are stored in
  mixed case ("Mr John Smith") — `LIKE '%SMITH%'` silently returned 0 rows
  against 16,322 real matches. Added `ilike` as a filter op (`filters.py`,
  same parameterization as `like`) in response — see the updated `Filter`
  shape under `query_rows` above.

## Error taxonomy (v1)

`TABLE_NOT_FOUND`, `TABLE_NOT_ALLOWED`, `COLUMN_NOT_FOUND`,
`RELATIONSHIP_NOT_FOUND`, `ROW_NOT_FOUND`, `INVALID_FILTER`,
`INVALID_CURSOR`, `LIMIT_EXCEEDED`, `QUERY_TIMEOUT`, `QUERY_FAILED`,
`PERMISSION_DENIED` — each returned as `{ code, message, hint? }`. Raw
driver/Postgres error text is never passed through to the agent.

Two additions made during implementation, beyond the list above from the
original design pass:

- `INVALID_CURSOR` — a `cursor` that's malformed, or was issued for a
  different `sort` than the current call is using. Split out from
  `INVALID_FILTER` because it's a distinct failure mode (stale/misused
  pagination state, not a bad predicate) worth letting the agent branch on
  separately. `INVALID_FILTER` is used more broadly than just WHERE
  predicates -- it also covers malformed structured parameters like a
  `primary_key`/`from_primary_key` map that doesn't match the table's
  actual key columns.
- `QUERY_FAILED` — catch-all for a Postgres error that isn't one of the
  above (e.g. a type mismatch inside an aggregate expression). Exists so
  "the database rejected this" is still a structured, branchable response
  rather than an uncaught exception, without trying to enumerate every
  possible Postgres error up front.

`PERMISSION_DENIED` is defined but unused in v1 -- it's reserved for
column-level access control (denying a specific sensitive column to a
specific caller), which doesn't exist yet; see "transform" above. Today,
the only permission boundary is table/schema-level (`TABLE_NOT_ALLOWED`).

`QUERY_TIMEOUT` is backed by a real Postgres `statement_timeout` set at the
connection level (`SET statement_timeout = …` on every pooled connection at
checkout), not an application-side `asyncio.wait_for` race — a runaway
query is killed by Postgres itself, not just abandoned by the client while
still consuming server resources.

## Stack

Python, `asyncpg` for the database layer, `mcp` (official Python SDK,
`FastMCP`) for the protocol layer.
