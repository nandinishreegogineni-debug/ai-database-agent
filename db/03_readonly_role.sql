-- =====================================================================
-- Read-only login role for the AI agent  (layer 1 of 3 of read-only enforcement)
--
--   psql -d shopdb -v agent_password=change-me -v schema=shop -f 03_readonly_role.sql
--
-- Works on any database: connect to the target DB, pass the schema that holds your data.
-- Run as superuser / database owner. Idempotent (safe to re-run).
-- =====================================================================
\if :{?agent_password}
\else
  \set agent_password agent_ro_pw_change_me
\endif
\if :{?schema}
\else
  \set schema shop
\endif
SELECT current_database() AS dbname \gset

DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ai_agent_ro') THEN
    CREATE ROLE ai_agent_ro LOGIN;
  END IF;
END $$;

ALTER ROLE ai_agent_ro WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
      CONNECTION LIMIT 20 PASSWORD :'agent_password';

-- Session defaults: every transaction is READ ONLY, and runaway work is cut off.
ALTER ROLE ai_agent_ro SET default_transaction_read_only = on;
ALTER ROLE ai_agent_ro SET statement_timeout = '30s';
ALTER ROLE ai_agent_ro SET lock_timeout = '2s';
ALTER ROLE ai_agent_ro SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE ai_agent_ro SET search_path = :"schema", public;

-- Database: may connect, may NOT create schemas or TEMP tables
-- (temp tables are writable even inside READ ONLY transactions, so TEMP is revoked).
REVOKE ALL ON DATABASE :"dbname" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"dbname" TO ai_agent_ro;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

-- Data: SELECT only. No INSERT / UPDATE / DELETE / TRUNCATE / REFERENCES / TRIGGER.
GRANT USAGE ON SCHEMA :"schema" TO ai_agent_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA :"schema" TO ai_agent_ro;
ALTER DEFAULT PRIVILEGES IN SCHEMA :"schema" GRANT SELECT ON TABLES TO ai_agent_ro;
-- sequences: no USAGE/UPDATE -> nextval()/setval() are impossible

-- Monitoring (read-only): see pg_stat_statements text, pg_stat_activity, all settings.
GRANT pg_read_all_stats    TO ai_agent_ro;
GRANT pg_read_all_settings TO ai_agent_ro;
GRANT USAGE ON SCHEMA public TO ai_agent_ro;   -- pg_stat_statements view + hypopg functions live here

-- Large objects are creatable by PUBLIC by default; close that write path.
REVOKE EXECUTE ON FUNCTION lo_create(oid), lo_creat(integer), lo_from_bytea(oid, bytea),
                           lo_import(text), lo_import(text, oid), lo_put(oid, bigint, bytea),
                           lo_unlink(oid), lo_truncate(integer, integer), lo_truncate64(integer, bigint)
  FROM PUBLIC;

-- Sanity report: every column except rolname must be false / 0
SELECT r.rolname, r.rolsuper, r.rolcreatedb, r.rolcreaterole,
       has_database_privilege('ai_agent_ro', current_database(), 'TEMP')   AS can_temp,
       has_schema_privilege('ai_agent_ro', :'schema', 'CREATE')            AS can_create_in_schema,
       (SELECT count(*) FROM pg_tables t
         WHERE t.schemaname = :'schema'
           AND has_table_privilege('ai_agent_ro', format('%I.%I', t.schemaname, t.tablename),
                                   'INSERT,UPDATE,DELETE,TRUNCATE'))      AS writable_tables
FROM pg_roles r WHERE r.rolname = 'ai_agent_ro';
