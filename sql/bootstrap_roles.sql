-- Creates the two Postgres roles this server's two connection pools
-- authenticate as: mcp_agent (AGENT_DATABASE_URL) and mcp_audit_writer
-- (AUDIT_DATABASE_URL), with exactly the grants each needs and nothing
-- else -- no CREATE, no cross-schema access, no superuser.
--
-- This is a REQUIRED step, not optional hardening: the app cannot create
-- Postgres roles for itself (that's inherently a superuser/CREATEROLE
-- operation), so this must be run by hand, once, before the app is
-- started for the first time -- see README.md "Setup".
--
-- Run AFTER sql/audit_schema.sql (the GRANTs on audit.query_log below
-- need that table to already exist), as a superuser or a role with
-- CREATEROLE + GRANT on this database:
--
--   psql "$SUPERUSER_DATABASE_URL" -f sql/audit_schema.sql
--   psql "$SUPERUSER_DATABASE_URL" \
--     -v agent_password='<pick a real password>' \
--     -v audit_writer_password='<pick a real password>' \
--     -f sql/bootstrap_roles.sql
--
-- Pass each password as-is. :'agent_password' below makes psql quote and
-- escape it, so a password containing a quote or space is fine. Don't add
-- extra quotes inside the value: they would become part of the password.
--
-- All or nothing: the script stops at the first error, exits non-zero,
-- and rolls back, so there are never roles with only some of their grants.
-- A missing or empty password is an error (an empty one would clear the
-- role's password rather than set one).
--
-- Idempotent: safe to re-run (e.g. to rotate a password) -- each role is
-- created only if missing, its password is then set, and every
-- GRANT/REVOKE below is naturally idempotent.
--
-- psql never substitutes :'variables' inside a DO $$ ... $$ block, so
-- this script uses \gexec and plain statements instead.

\set ON_ERROR_STOP on

\if :{?agent_password}
\else
  \set agent_password ''
\endif
\if :{?audit_writer_password}
\else
  \set audit_writer_password ''
\endif

BEGIN;

SELECT 'DO $$ BEGIN RAISE EXCEPTION ''agent_password is missing or empty: pass -v agent_password=...''; END $$'
WHERE :'agent_password' = '' \gexec
SELECT 'DO $$ BEGIN RAISE EXCEPTION ''audit_writer_password is missing or empty: pass -v audit_writer_password=...''; END $$'
WHERE :'audit_writer_password' = '' \gexec

SELECT 'CREATE ROLE mcp_agent'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'mcp_agent') \gexec
ALTER ROLE mcp_agent LOGIN PASSWORD :'agent_password';

GRANT USAGE ON SCHEMA public TO mcp_agent;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO mcp_agent;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO mcp_agent;
-- Explicit, not relying on the absence of a grant: mcp_agent has zero
-- access to the audit schema, regardless of any default PUBLIC-role grant.
REVOKE ALL ON SCHEMA audit FROM mcp_agent;
REVOKE ALL ON ALL TABLES IN SCHEMA audit FROM mcp_agent;

SELECT 'CREATE ROLE mcp_audit_writer'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'mcp_audit_writer') \gexec
ALTER ROLE mcp_audit_writer LOGIN PASSWORD :'audit_writer_password';

GRANT USAGE ON SCHEMA audit TO mcp_audit_writer;
GRANT SELECT, INSERT, DELETE ON audit.query_log TO mcp_audit_writer;
-- Explicit, same reasoning as above, in the other direction.
REVOKE ALL ON SCHEMA public FROM mcp_audit_writer;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM mcp_audit_writer;

COMMIT;
