-- Audit schema for query_id provenance records.
--
-- The app will run the CREATE SCHEMA/TABLE statements below itself at
-- startup if AUDIT_AUTO_MIGRATE=true. In production (and anywhere the
-- mcp_audit_writer role from sql/bootstrap_roles.sql is in use), set
-- AUDIT_AUTO_MIGRATE=false and run this file once yourself, as a
-- privileged role, BEFORE sql/bootstrap_roles.sql -- mcp_audit_writer
-- deliberately has no CREATE privilege, so it can't run this on its own.

CREATE SCHEMA IF NOT EXISTS audit;

CREATE TABLE IF NOT EXISTS audit.query_log (
    query_id                uuid PRIMARY KEY,
    tool_name               text NOT NULL,
    tables                  text[] NOT NULL,
    filters                 jsonb,
    sort                    jsonb,
    columns                 jsonb,
    row_limit               integer,
    row_count_returned      integer,
    contributing_row_count  bigint,
    as_of                   timestamptz NOT NULL,
    created_at              timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS query_log_created_at_idx ON audit.query_log (created_at);

-- Role creation and grants (mcp_agent, mcp_audit_writer) are in
-- sql/bootstrap_roles.sql, not here -- run that file next. It's a real,
-- runnable script, not a template to copy out of a comment.
