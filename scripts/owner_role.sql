-- QueryMind owner role: create it (once per server), let it run migrations in
-- the CURRENT database, and make it the owner of QueryMind's existing schema
-- objects. Idempotent.
--
-- Run by an administrator (a superuser), connected to the target database,
-- BEFORE scripts/app_role.sql. Never run automatically. Example for the Docker
-- Compose database:
--
--   docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
--     < scripts/owner_role.sql
--
-- Optional: -v owner_role=<name> (default querymind_owner).
--
-- Password: never set, printed or stored here. Set it interactively so psql
-- hashes it (SCRAM) before it leaves your terminal:
--
--   docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
--   \password querymind_owner
--
-- then put the same role name and password in OWNER_DB_USER / OWNER_DB_PASSWORD.
-- The owner is used by Alembic and administrative commands only, never by the
-- running application.
--
-- What the role gets:
--   * LOGIN, CONNECTION LIMIT 3; NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT
--     NOREPLICATION NOBYPASSRLS; no role memberships.
--   * CONNECT and CREATE on this database (CREATE: migrations create the
--     querymind_internal schema); USAGE and CREATE on schema public.
--   * Ownership of the six application tables and alembic_version (their
--     identity sequences follow), of schema querymind_internal and of every
--     table, sequence and function in it, when they exist. Existing grants to other roles
--     (for example the read-only role's SELECT) are kept.
--
-- The script refuses to touch an existing role that is a superuser, the
-- current user, the owner of the database itself, a member of any role, or
-- one holding grants on QueryMind tables it does not own (the runtime or
-- read-only role).

\set ON_ERROR_STOP on
\if :{?owner_role}
\else
  \set owner_role querymind_owner
\endif
SELECT pg_catalog.set_config('querymind.owner_role', :'owner_role', false);

-- ---- everything below is plain SQL (tests apply this part directly) ----
DO $owner$
DECLARE
  owner_role text := pg_catalog.current_setting('querymind.owner_role');
  db         text := pg_catalog.current_database();
  public_tables text[] := ARRAY['customers', 'order_items', 'orders', 'payments', 'products', 'reviews',
                                'alembic_version'];
  existing   pg_catalog.pg_roles%ROWTYPE;
  obj        record;
BEGIN
  IF owner_role !~ '^[a-z_][a-z0-9_]{0,62}$' THEN
    RAISE EXCEPTION 'owner_role must be a plain lower-case identifier';
  END IF;
  IF owner_role = current_user OR owner_role = session_user THEN
    RAISE EXCEPTION 'refusing to use role % as the owner role: it is the current user', owner_role;
  END IF;

  SELECT * INTO existing FROM pg_catalog.pg_roles WHERE rolname = owner_role;
  IF FOUND THEN
    IF existing.rolsuper THEN
      RAISE EXCEPTION 'refusing to modify role %: it is a superuser', owner_role;
    END IF;
    -- Owning the database itself is more than migrations need (and implies
    -- membership of pg_database_owner); the owner connection guard refuses it.
    IF existing.oid = (SELECT datdba FROM pg_catalog.pg_database WHERE datname = db) THEN
      RAISE EXCEPTION 'refusing to modify role %: it owns database %; give the database to the administrator', owner_role, db;
    END IF;
    IF EXISTS (SELECT FROM pg_catalog.pg_auth_members WHERE member = existing.oid) THEN
      RAISE EXCEPTION 'refusing to modify role %: it is a member of other roles; remove them first', owner_role;
    END IF;
    -- The runtime and read-only roles hold grants on QueryMind tables they do
    -- not own; the owner never needs one. Keeps the three roles separate.
    IF EXISTS (SELECT FROM pg_catalog.pg_class c CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) a
               WHERE c.relnamespace IN ('public'::pg_catalog.regnamespace,
                                        pg_catalog.to_regnamespace('querymind_internal'))
                 AND a.grantee = existing.oid AND c.relowner <> existing.oid)
       OR EXISTS (SELECT FROM pg_catalog.pg_attribute att
                  JOIN pg_catalog.pg_class c ON c.oid = att.attrelid
                  CROSS JOIN LATERAL pg_catalog.aclexplode(att.attacl) a
                  WHERE c.relnamespace IN ('public'::pg_catalog.regnamespace,
                                           pg_catalog.to_regnamespace('querymind_internal'))
                    AND a.grantee = existing.oid AND c.relowner <> existing.oid) THEN
      RAISE EXCEPTION 'refusing to modify role %: it has grants on QueryMind tables (is it the runtime or read-only role?)', owner_role;
    END IF;
  ELSE
    EXECUTE pg_catalog.format('CREATE ROLE %I LOGIN', owner_role);
  END IF;

  -- Attributes are (re)asserted every run. No role-level timeouts: migrations
  -- may legitimately take longer than application statements.
  EXECUTE pg_catalog.format(
    'ALTER ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 3',
    owner_role);

  EXECUTE pg_catalog.format('GRANT CONNECT, CREATE ON DATABASE %I TO %I', db, owner_role);
  EXECUTE pg_catalog.format('GRANT USAGE, CREATE ON SCHEMA public TO %I', owner_role);

  -- Ownership of what already exists (a database created before this script).
  FOR obj IN
    SELECT c.relname
    FROM pg_catalog.pg_class c
    WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
      AND c.relname = ANY (public_tables)
  LOOP
    EXECUTE pg_catalog.format('ALTER TABLE public.%I OWNER TO %I', obj.relname, owner_role);
  END LOOP;

  IF pg_catalog.to_regnamespace('querymind_internal') IS NOT NULL THEN
    EXECUTE pg_catalog.format('ALTER SCHEMA querymind_internal OWNER TO %I', owner_role);
    FOR obj IN
      SELECT c.relname, c.relkind
      FROM pg_catalog.pg_class c
      WHERE c.relnamespace = 'querymind_internal'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm', 'S')
        -- sequences owned by a table column move with their table
        AND NOT (c.relkind = 'S' AND EXISTS (
          SELECT FROM pg_catalog.pg_depend dep
          WHERE dep.objid = c.oid AND dep.classid = 'pg_catalog.pg_class'::regclass AND dep.deptype IN ('a', 'i')))
    LOOP
      EXECUTE pg_catalog.format(
        'ALTER %s querymind_internal.%I OWNER TO %I',
        CASE obj.relkind WHEN 'S' THEN 'SEQUENCE' WHEN 'v' THEN 'VIEW' WHEN 'm' THEN 'MATERIALIZED VIEW' ELSE 'TABLE' END,
        obj.relname, owner_role);
    END LOOP;
    -- Functions in the schema (the approvals guard trigger's function).
    FOR obj IN
      SELECT p.oid::pg_catalog.regprocedure AS signature
      FROM pg_catalog.pg_proc p
      WHERE p.pronamespace = 'querymind_internal'::regnamespace
    LOOP
      EXECUTE pg_catalog.format('ALTER FUNCTION %s OWNER TO %I', obj.signature, owner_role);
    END LOOP;
  END IF;
END
$owner$;
