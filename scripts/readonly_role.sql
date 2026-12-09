-- QueryMind read-only query role: create it (once per server) and grant it
-- exactly what validated queries need in the CURRENT database. Idempotent.
--
-- Run by an administrator (a superuser), connected to the target database.
-- Never run automatically. Example for the Docker Compose database:
--
--   docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
--     < scripts/readonly_role.sql
--
-- Optional: -v ro_role=<name> (default querymind_readonly).
--
-- Password: this script never sets, prints or stores one. Set it afterwards
-- interactively, so it is hashed (SCRAM) by psql before it leaves your
-- terminal and never appears in shell history, process lists or server logs:
--
--   docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
--   \password querymind_readonly
--
-- then put the same role name and password in QUERY_DB_USER / QUERY_DB_PASSWORD.
-- Until a password is set, the role cannot log in.
--
-- What the role gets (and nothing else):
--   * LOGIN, CONNECTION LIMIT 5; NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT
--     NOREPLICATION NOBYPASSRLS; no role memberships.
--   * Defaults: read-only transactions, search_path = pg_catalog, timeouts,
--     work_mem = 16MB and temp_file_limit = 64MB. temp_file_limit can only be
--     set by a superuser, so the role cannot raise it; the executor refuses to
--     run unless the session shows exactly QUERY_TEMP_FILE_LIMIT_KB (65536).
--   * CONNECT on this database, USAGE on schema public, and SELECT on the six
--     application tables. No access to alembic_version or any sequence.
-- Database-wide: TEMP is revoked from PUBLIC (CONNECT for other users is kept),
-- and CREATE on schema public is revoked from PUBLIC (already the default on
-- PostgreSQL 15+).
--
-- Nothing on schema querymind_internal: anything granted there before is revoked.
--
-- The script refuses the names querymind_app and querymind_owner, and an
-- existing role that is a superuser, the current user, the database owner, a
-- member of any role, that owns objects, or that holds grants on
-- querymind_internal tables (the runtime role under another name).

\set ON_ERROR_STOP on
\if :{?ro_role}
\else
  \set ro_role querymind_readonly
\endif
SELECT pg_catalog.set_config('querymind.ro_role', :'ro_role', false);

-- ---- everything below is plain SQL (tests apply this part directly) ----
DO $setup$
DECLARE
  ro_role   text := pg_catalog.current_setting('querymind.ro_role');
  db        text := pg_catalog.current_database();
  app_tables text[] := ARRAY['customers', 'order_items', 'orders', 'payments', 'products', 'reviews'];
  existing  pg_catalog.pg_roles%ROWTYPE;
  missing   text;
BEGIN
  IF ro_role !~ '^[a-z_][a-z0-9_]{0,62}$' THEN
    RAISE EXCEPTION 'ro_role must be a plain lower-case identifier';
  END IF;
  -- The default names of the other two QueryMind roles: never the query role.
  IF ro_role IN ('querymind_app', 'querymind_owner') THEN
    RAISE EXCEPTION 'refusing to use role % as the read-only role: it is a QueryMind runtime or owner role name', ro_role;
  END IF;
  IF ro_role = current_user OR ro_role = session_user
     OR ro_role = (SELECT pg_catalog.pg_get_userbyid(datdba) FROM pg_catalog.pg_database WHERE datname = db) THEN
    RAISE EXCEPTION 'refusing to use role % as the read-only role: it is the current user or database owner', ro_role;
  END IF;

  SELECT * INTO existing FROM pg_catalog.pg_roles WHERE rolname = ro_role;
  IF FOUND THEN
    IF existing.rolsuper THEN
      RAISE EXCEPTION 'refusing to modify role %: it is a superuser', ro_role;
    END IF;
    IF EXISTS (SELECT FROM pg_catalog.pg_auth_members WHERE member = existing.oid) THEN
      RAISE EXCEPTION 'refusing to modify role %: it is a member of other roles; remove them first', ro_role;
    END IF;
    IF EXISTS (SELECT FROM pg_catalog.pg_shdepend WHERE refobjid = existing.oid AND deptype = 'o') THEN
      RAISE EXCEPTION 'refusing to modify role %: it owns database objects', ro_role;
    END IF;
    -- The runtime role (whatever it is called) holds grants on the internal
    -- tables; the query role never does. Keeps the three roles separate.
    IF EXISTS (SELECT FROM pg_catalog.pg_class c CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) a
               WHERE c.relnamespace = pg_catalog.to_regnamespace('querymind_internal') AND a.grantee = existing.oid)
       OR EXISTS (SELECT FROM pg_catalog.pg_attribute att
                  JOIN pg_catalog.pg_class c ON c.oid = att.attrelid
                  CROSS JOIN LATERAL pg_catalog.aclexplode(att.attacl) a
                  WHERE c.relnamespace = pg_catalog.to_regnamespace('querymind_internal')
                    AND a.grantee = existing.oid) THEN
      RAISE EXCEPTION 'refusing to modify role %: it has grants on querymind_internal tables (is it the runtime role?)', ro_role;
    END IF;
  ELSE
    EXECUTE pg_catalog.format('CREATE ROLE %I LOGIN', ro_role);
  END IF;

  SELECT pg_catalog.string_agg(t, ', ') INTO missing
  FROM pg_catalog.unnest(app_tables) AS t
  WHERE pg_catalog.to_regclass(pg_catalog.format('public.%I', t)) IS NULL;
  IF missing IS NOT NULL THEN
    RAISE EXCEPTION 'application tables missing in database %: % (run migrations first)', db, missing;
  END IF;

  -- Attributes and defaults are (re)asserted every run.
  EXECUTE pg_catalog.format(
    'ALTER ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 5',
    ro_role);
  EXECUTE pg_catalog.format('ALTER ROLE %I SET default_transaction_read_only = on', ro_role);
  EXECUTE pg_catalog.format('ALTER ROLE %I SET search_path = pg_catalog', ro_role);
  EXECUTE pg_catalog.format('ALTER ROLE %I SET statement_timeout = %L', ro_role, '5s');
  EXECUTE pg_catalog.format('ALTER ROLE %I SET transaction_timeout = %L', ro_role, '10s');
  EXECUTE pg_catalog.format('ALTER ROLE %I SET idle_in_transaction_session_timeout = %L', ro_role, '10s');
  EXECUTE pg_catalog.format('ALTER ROLE %I SET lock_timeout = %L', ro_role, '1s');
  EXECUTE pg_catalog.format('ALTER ROLE %I SET work_mem = %L', ro_role, '16MB');
  EXECUTE pg_catalog.format('ALTER ROLE %I SET temp_file_limit = %L', ro_role, '64MB');

  -- Database: PUBLIC keeps CONNECT; only TEMP is taken away.
  EXECUTE pg_catalog.format('REVOKE TEMP ON DATABASE %I FROM PUBLIC', db);
  EXECUTE pg_catalog.format('REVOKE CREATE, TEMP ON DATABASE %I FROM %I', db, ro_role);
  EXECUTE pg_catalog.format('GRANT CONNECT ON DATABASE %I TO %I', db, ro_role);

  -- Schema public: USAGE only.
  REVOKE CREATE ON SCHEMA public FROM PUBLIC;
  EXECUTE pg_catalog.format('REVOKE CREATE ON SCHEMA public FROM %I', ro_role);
  EXECUTE pg_catalog.format('GRANT USAGE ON SCHEMA public TO %I', ro_role);

  -- Tables and sequences: clear anything granted before, then SELECT on the six.
  EXECUTE pg_catalog.format('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %I', ro_role);
  EXECUTE pg_catalog.format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM %I', ro_role);
  EXECUTE pg_catalog.format(
    'GRANT SELECT ON %s TO %I',
    (SELECT pg_catalog.string_agg(pg_catalog.format('public.%I', t), ', ') FROM pg_catalog.unnest(app_tables) AS t),
    ro_role);

  -- Schema querymind_internal (when it exists): nothing at all, whatever was
  -- granted before (schema USAGE/CREATE, function EXECUTE, sequences).
  IF pg_catalog.to_regnamespace('querymind_internal') IS NOT NULL THEN
    EXECUTE pg_catalog.format('REVOKE ALL ON SCHEMA querymind_internal FROM %I', ro_role);
    EXECUTE pg_catalog.format('REVOKE ALL ON ALL TABLES IN SCHEMA querymind_internal FROM %I', ro_role);
    EXECUTE pg_catalog.format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA querymind_internal FROM %I', ro_role);
    EXECUTE pg_catalog.format('REVOKE ALL ON ALL FUNCTIONS IN SCHEMA querymind_internal FROM %I', ro_role);
  END IF;
END
$setup$;
