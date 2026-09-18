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
--     -v agent_password="'<pick a real password>'" \
--     -v audit_writer_password="'<pick a real password>'" \
--     -f sql/bootstrap_roles.sql
--
-- (The extra single quotes inside -v's value are what let psql substitute
-- :'agent_password' as a properly-escaped SQL string literal below --
-- without them a password containing a quote or space would break the
-- generated SQL.)
--
-- Idempotent: safe to re-run (e.g. to rotate a password) -- role creation
-- is skipped if the role already exists (existing password is updated
-- instead), and every GRANT/REVOKE below is naturally idempotent.

DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'mcp_agent') THEN
    CREATE ROLE mcp_agent LOGIN PASSWORD :'agent_password';
  ELSE
    ALTER ROLE mcp_agent LOGIN PASSWORD :'agent_password';
  END IF;
END
$$;

GRANT USAGE ON SCHEMA public TO mcp_agent;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO mcp_agent;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO mcp_agent;
-- Explicit, not relying on the absence of a grant: mcp_agent has zero
-- access to the audit schema, regardless of any default PUBLIC-role grant.
REVOKE ALL ON SCHEMA audit FROM mcp_agent;
REVOKE ALL ON ALL TABLES IN SCHEMA audit FROM mcp_agent;

DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'mcp_audit_writer') THEN
    CREATE ROLE mcp_audit_writer LOGIN PASSWORD :'audit_writer_password';
  ELSE
    ALTER ROLE mcp_audit_writer LOGIN PASSWORD :'audit_writer_password';
  END IF;
END
$$;

GRANT USAGE ON SCHEMA audit TO mcp_audit_writer;
GRANT SELECT, INSERT, DELETE ON audit.query_log TO mcp_audit_writer;
-- Explicit, same reasoning as above, in the other direction.
REVOKE ALL ON SCHEMA public FROM mcp_audit_writer;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM mcp_audit_writer;
