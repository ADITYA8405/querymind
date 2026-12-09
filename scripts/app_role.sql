-- QueryMind runtime role: create it (once per server) and grant it exactly
-- what the running FastAPI application needs in the CURRENT database.
-- Idempotent: re-run it after every migration that creates or recreates one of
-- the tables below (a recreated table has no grants: the app fails closed).
--
-- Run by an administrator (a superuser), connected to the target database,
-- AFTER migrations (it needs the querymind_internal tables). Never run
-- automatically. Example for the Docker Compose database:
--
--   docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
--     < scripts/app_role.sql
--
-- Optional: -v app_role=<name> (default querymind_app).
--
-- Password: never set, printed or stored here. Set it interactively so psql
-- hashes it (SCRAM) before it leaves your terminal:
--
--   docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
--   \password querymind_app
--
-- then put the same role name and password in APP_DB_USER / APP_DB_PASSWORD.
--
-- What the role gets (and nothing else). Derived from the statements
-- app/services/approval_service.py and app/auth/service.py run; the health
-- check only runs SELECT 1:
--   * LOGIN, CONNECTION LIMIT 20; NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT
--     NOREPLICATION NOBYPASSRLS; no role memberships; owns nothing.
--   * Defaults: search_path = pg_catalog (all its SQL is schema-qualified),
--     statement_timeout 5s, lock_timeout 5s, idle_in_transaction_session_timeout
--     30s, transaction_timeout 30s.
--   * CONNECT on this database (no CREATE, no TEMP).
--   * USAGE on schema querymind_internal (no CREATE).
--   * On querymind_internal.query_approvals:
--       SELECT                      issue() RETURNING, consume() row read
--       INSERT (id, user_id, nonce, sql, row_limit, tables, limit_adjusted,
--               question, explanation, expires_at)     issue()
--       UPDATE (consumed_at, status, error_code, row_count, finished_at)
--                                   consume(), record_outcome(); also what
--                                   SELECT ... FOR UPDATE requires
--     No DELETE, TRUNCATE, REFERENCES or TRIGGER. The signed fields (sql,
--     nonce, row_limit, tables, expires_at, user_id) cannot be changed after
--     insert; the table's trigger also refuses to reset a consumed approval.
--   * On querymind_internal.users (accounts are managed by the operator
--     command as the owner; the runtime role cannot create users, change
--     password hashes or enable/disable accounts):
--       SELECT (id, email, display_name, password_hash, is_active,
--               password_changed_at)          sign-in and session lookup
--       no INSERT, UPDATE, DELETE.
--   * On querymind_internal.user_sessions:
--       SELECT                                 session lookup, RETURNING
--       INSERT (id, user_id, token_hash, last_seen_at, expires_at)   sign-in
--       UPDATE (last_seen_at, revoked_at)      idle refresh, sign-out,
--                                              rotation at sign-in
--       no DELETE (expired rows are purged by the operator command).
--   * On querymind_internal.login_throttle:
--       SELECT, INSERT (key_hash, window_start, attempts),
--       UPDATE (window_start, attempts)       count attempts, reset on success
--       no DELETE.
--   * Nothing on the six application tables, alembic_version, any sequence or
--     any other schema. (PostgreSQL grants USAGE on schema public to PUBLIC;
--     the role has no privileges on anything in it.)
-- Database-wide, as scripts/readonly_role.sql: TEMP is revoked from PUBLIC and
-- CREATE on schema public is revoked from PUBLIC.
--
-- The script refuses to touch an existing role that is a superuser, the
-- current user, the database owner, a member of any role, that owns objects,
-- or that has privileges on the application tables (the read-only role).

\set ON_ERROR_STOP on
\if :{?app_role}
\else
  \set app_role querymind_app
\endif
SELECT pg_catalog.set_config('querymind.app_role', :'app_role', false);

-- ---- everything below is plain SQL (tests apply this part directly) ----
DO $app$
DECLARE
  app_role text := pg_catalog.current_setting('querymind.app_role');
  db       text := pg_catalog.current_database();
  existing pg_catalog.pg_roles%ROWTYPE;
  required_tables text[] := ARRAY['query_approvals', 'users', 'user_sessions', 'login_throttle'];
  tbl      text;
BEGIN
  IF app_role !~ '^[a-z_][a-z0-9_]{0,62}$' THEN
    RAISE EXCEPTION 'app_role must be a plain lower-case identifier';
  END IF;
  IF app_role = current_user OR app_role = session_user
     OR app_role = (SELECT pg_catalog.pg_get_userbyid(datdba) FROM pg_catalog.pg_database WHERE datname = db) THEN
    RAISE EXCEPTION 'refusing to use role % as the runtime role: it is the current user or database owner', app_role;
  END IF;

  SELECT * INTO existing FROM pg_catalog.pg_roles WHERE rolname = app_role;
  IF FOUND THEN
    IF existing.rolsuper THEN
      RAISE EXCEPTION 'refusing to modify role %: it is a superuser', app_role;
    END IF;
    IF EXISTS (SELECT FROM pg_catalog.pg_auth_members WHERE member = existing.oid) THEN
      RAISE EXCEPTION 'refusing to modify role %: it is a member of other roles; remove them first', app_role;
    END IF;
    IF EXISTS (SELECT FROM pg_catalog.pg_shdepend WHERE refobjid = existing.oid AND deptype = 'o') THEN
      RAISE EXCEPTION 'refusing to modify role %: it owns database objects', app_role;
    END IF;
    -- The read-only query role holds SELECT on the application tables; the
    -- runtime role never does. Keeps the three roles separate.
    IF EXISTS (SELECT FROM pg_catalog.pg_class c CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) a
               WHERE c.relnamespace = 'public'::pg_catalog.regnamespace AND a.grantee = existing.oid)
       OR EXISTS (SELECT FROM pg_catalog.pg_attribute att
                  JOIN pg_catalog.pg_class c ON c.oid = att.attrelid
                  CROSS JOIN LATERAL pg_catalog.aclexplode(att.attacl) a
                  WHERE c.relnamespace = 'public'::pg_catalog.regnamespace AND a.grantee = existing.oid) THEN
      RAISE EXCEPTION 'refusing to modify role %: it has privileges on application tables (is it the read-only query role?)', app_role;
    END IF;
  END IF;

  FOREACH tbl IN ARRAY required_tables LOOP
    IF pg_catalog.to_regclass('querymind_internal.' || tbl) IS NULL THEN
      RAISE EXCEPTION 'querymind_internal.% is missing in database % (run migrations first)', tbl, db;
    END IF;
  END LOOP;

  IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = app_role) THEN
    EXECUTE pg_catalog.format('CREATE ROLE %I LOGIN', app_role);
  END IF;

  -- Attributes and defaults are (re)asserted every run.
  EXECUTE pg_catalog.format(
    'ALTER ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 20',
    app_role);
  EXECUTE pg_catalog.format('ALTER ROLE %I SET search_path = pg_catalog', app_role);
  EXECUTE pg_catalog.format('ALTER ROLE %I SET statement_timeout = %L', app_role, '5s');
  EXECUTE pg_catalog.format('ALTER ROLE %I SET lock_timeout = %L', app_role, '5s');
  EXECUTE pg_catalog.format('ALTER ROLE %I SET idle_in_transaction_session_timeout = %L', app_role, '30s');
  EXECUTE pg_catalog.format('ALTER ROLE %I SET transaction_timeout = %L', app_role, '30s');

  -- Database: PUBLIC keeps CONNECT; TEMP is taken away.
  EXECUTE pg_catalog.format('REVOKE TEMP ON DATABASE %I FROM PUBLIC', db);
  EXECUTE pg_catalog.format('REVOKE CREATE, TEMP ON DATABASE %I FROM %I', db, app_role);
  EXECUTE pg_catalog.format('GRANT CONNECT ON DATABASE %I TO %I', db, app_role);

  -- Schema public: nothing beyond what PUBLIC has; clear anything granted before.
  REVOKE CREATE ON SCHEMA public FROM PUBLIC;
  EXECUTE pg_catalog.format('REVOKE CREATE ON SCHEMA public FROM %I', app_role);
  EXECUTE pg_catalog.format('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %I', app_role);
  EXECUTE pg_catalog.format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM %I', app_role);

  -- Schema querymind_internal: USAGE, then exactly the approval privileges.
  -- REVOKE ALL on a table also removes its column privileges.
  EXECUTE pg_catalog.format('REVOKE ALL ON SCHEMA querymind_internal FROM %I', app_role);
  EXECUTE pg_catalog.format('GRANT USAGE ON SCHEMA querymind_internal TO %I', app_role);
  EXECUTE pg_catalog.format('REVOKE ALL ON ALL TABLES IN SCHEMA querymind_internal FROM %I', app_role);
  EXECUTE pg_catalog.format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA querymind_internal FROM %I', app_role);
  EXECUTE pg_catalog.format('GRANT SELECT ON querymind_internal.query_approvals TO %I', app_role);
  EXECUTE pg_catalog.format(
    'GRANT INSERT (id, user_id, nonce, sql, row_limit, tables, limit_adjusted, question, explanation, expires_at) '
    'ON querymind_internal.query_approvals TO %I', app_role);
  EXECUTE pg_catalog.format(
    'GRANT UPDATE (consumed_at, status, error_code, row_count, finished_at) '
    'ON querymind_internal.query_approvals TO %I', app_role);

  -- Accounts: read only, and only the columns sign-in needs.
  EXECUTE pg_catalog.format(
    'GRANT SELECT (id, email, display_name, password_hash, is_active, password_changed_at) '
    'ON querymind_internal.users TO %I', app_role);

  -- Sessions.
  EXECUTE pg_catalog.format('GRANT SELECT ON querymind_internal.user_sessions TO %I', app_role);
  EXECUTE pg_catalog.format(
    'GRANT INSERT (id, user_id, token_hash, last_seen_at, expires_at) ON querymind_internal.user_sessions TO %I',
    app_role);
  EXECUTE pg_catalog.format(
    'GRANT UPDATE (last_seen_at, revoked_at) ON querymind_internal.user_sessions TO %I', app_role);

  -- Sign-in throttling.
  EXECUTE pg_catalog.format('GRANT SELECT ON querymind_internal.login_throttle TO %I', app_role);
  EXECUTE pg_catalog.format(
    'GRANT INSERT (key_hash, window_start, attempts) ON querymind_internal.login_throttle TO %I', app_role);
  EXECUTE pg_catalog.format(
    'GRANT UPDATE (window_start, attempts) ON querymind_internal.login_throttle TO %I', app_role);
END
$app$;
