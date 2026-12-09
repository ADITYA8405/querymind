"""scripts/readonly_role.sql, applied to the test database only: the role's
exact attributes, settings and privileges, idempotency and refusals.

All checks read the catalogs as the test database's admin connection.
"""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError, InternalError

from tests.conftest import (
    apply_readonly_role_script,
    assert_test_database,
    drop_test_role,
)

APP_TABLES = {"customers", "order_items", "orders", "payments", "products", "reviews"}

EXPECTED_ROLE_SETTINGS = {
    "default_transaction_read_only=on",
    "search_path=pg_catalog",
    "statement_timeout=5s",
    "transaction_timeout=10s",
    "idle_in_transaction_session_timeout=10s",
    "lock_timeout=1s",
    "work_mem=16MB",
    "temp_file_limit=64MB",
}

TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN")


def scalar(engine, sql, **params):
    with engine.connect() as conn:
        return conn.scalar(text(sql), params)


def rows(engine, sql, **params):
    with engine.connect() as conn:
        return [tuple(row) for row in conn.execute(text(sql), params)]


def privilege_snapshot(engine, role):
    """Every explicit privilege the role holds, anywhere in the test database."""
    return {
        "relations": set(rows(engine, """
            SELECT n.nspname, c.relname, a.privilege_type
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) a
            WHERE a.grantee = pg_catalog.to_regrole(:r)""", r=role)),
        "columns": set(rows(engine, """
            SELECT c.relname, at.attname, a.privilege_type
            FROM pg_catalog.pg_attribute at
            JOIN pg_catalog.pg_class c ON c.oid = at.attrelid
            CROSS JOIN LATERAL pg_catalog.aclexplode(at.attacl) a
            WHERE a.grantee = pg_catalog.to_regrole(:r)""", r=role)),
        "schemas": set(rows(engine, """
            SELECT n.nspname, a.privilege_type
            FROM pg_catalog.pg_namespace n
            CROSS JOIN LATERAL pg_catalog.aclexplode(n.nspacl) a
            WHERE a.grantee = pg_catalog.to_regrole(:r)""", r=role)),
        "database": set(rows(engine, """
            SELECT a.privilege_type
            FROM pg_catalog.pg_database d
            CROSS JOIN LATERAL pg_catalog.aclexplode(d.datacl) a
            WHERE d.datname = pg_catalog.current_database()
              AND a.grantee = pg_catalog.to_regrole(:r)""", r=role)),
        "functions": scalar(engine, """
            SELECT count(*) FROM pg_catalog.pg_proc p
            CROSS JOIN LATERAL pg_catalog.aclexplode(p.proacl) a
            WHERE a.grantee = pg_catalog.to_regrole(:r)""", r=role),
        "default_acls": scalar(engine, """
            SELECT count(*) FROM pg_catalog.pg_default_acl d
            CROSS JOIN LATERAL pg_catalog.aclexplode(d.defaclacl) a
            WHERE d.defaclrole = pg_catalog.to_regrole(:r) OR a.grantee = pg_catalog.to_regrole(:r)""", r=role),
    }


EXPECTED_SNAPSHOT = {
    "relations": {("public", t, "SELECT") for t in APP_TABLES},
    "columns": set(),
    "schemas": {("public", "USAGE")},
    "database": {("CONNECT",)},
    "functions": 0,
    "default_acls": 0,
}


def test_role_attributes_are_exact(readonly_grants, readonly_role, test_engine):
    attrs = rows(test_engine, """
        SELECT rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin,
               rolreplication, rolbypassrls, rolconnlimit
        FROM pg_catalog.pg_roles WHERE rolname = :r""", r=readonly_role.name)
    assert attrs == [(False, False, False, False, True, False, False, 5)]


def test_role_has_no_memberships_and_owns_nothing(readonly_grants, readonly_role, test_engine):
    assert scalar(test_engine, """
        SELECT count(*) FROM pg_catalog.pg_auth_members
        WHERE member = pg_catalog.to_regrole(:r)""", r=readonly_role.name) == 0
    assert scalar(test_engine, """
        SELECT count(*) FROM pg_catalog.pg_shdepend
        WHERE refobjid = pg_catalog.to_regrole(:r) AND deptype = 'o'""", r=readonly_role.name) == 0


def test_role_defaults_are_exact(readonly_grants, readonly_role, test_engine):
    settings = scalar(test_engine, """
        SELECT setconfig FROM pg_catalog.pg_db_role_setting
        WHERE setrole = pg_catalog.to_regrole(:r) AND setdatabase = 0""", r=readonly_role.name)
    assert set(settings) == EXPECTED_ROLE_SETTINGS
    # Only role-wide settings: nothing per database.
    assert scalar(test_engine, """
        SELECT count(*) FROM pg_catalog.pg_db_role_setting
        WHERE setrole = pg_catalog.to_regrole(:r) AND setdatabase <> 0""", r=readonly_role.name) == 0


def test_explicit_privileges_are_exactly_select_on_the_six_tables(readonly_grants, readonly_role, test_engine):
    assert privilege_snapshot(test_engine, readonly_role.name) == EXPECTED_SNAPSHOT


def test_effective_privileges_on_every_public_relation(readonly_grants, readonly_role, test_engine):
    relations = rows(test_engine, """
        SELECT c.relname, c.relkind FROM pg_catalog.pg_class c
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'S', 'v', 'm', 'p', 'f')""")
    names = {name for name, _ in relations}
    assert APP_TABLES | {"alembic_version"} <= names
    assert any(kind == "S" for _, kind in relations)  # the id sequences exist

    effective = set()
    for name, kind in relations:
        privileges = ("USAGE", "SELECT", "UPDATE") if kind == "S" else TABLE_PRIVILEGES
        function = "has_sequence_privilege" if kind == "S" else "has_table_privilege"
        for privilege in privileges:
            if scalar(test_engine, f"SELECT pg_catalog.{function}(:r, :rel, :p)",
                      r=readonly_role.name, rel=f"public.{name}", p=privilege):
                effective.add((name, privilege))
    assert effective == {(t, "SELECT") for t in APP_TABLES}


def test_schema_and_database_privileges(readonly_grants, readonly_role, test_engine):
    r = readonly_role.name
    assert scalar(test_engine, "SELECT pg_catalog.has_schema_privilege(:r, 'public', 'USAGE')", r=r)
    assert not scalar(test_engine, "SELECT pg_catalog.has_schema_privilege(:r, 'public', 'CREATE')", r=r)
    db = scalar(test_engine, "SELECT pg_catalog.current_database()")
    assert scalar(test_engine, "SELECT pg_catalog.has_database_privilege(:r, :db, 'CONNECT')", r=r, db=db)
    assert not scalar(test_engine, "SELECT pg_catalog.has_database_privilege(:r, :db, 'TEMP')", r=r, db=db)
    assert not scalar(test_engine, "SELECT pg_catalog.has_database_privilege(:r, :db, 'CREATE')", r=r, db=db)


def test_public_keeps_connect_but_loses_temp(readonly_grants, test_engine):
    public = {p for (p,) in rows(test_engine, """
        SELECT a.privilege_type FROM pg_catalog.pg_database d
        CROSS JOIN LATERAL pg_catalog.aclexplode(d.datacl) a
        WHERE d.datname = pg_catalog.current_database() AND a.grantee = 0""")}
    assert public == {"CONNECT"}
    assert not scalar(test_engine, """
        SELECT pg_catalog.has_schema_privilege('public', 'public', 'CREATE')""")


def test_script_is_idempotent_and_removes_extra_privileges(readonly_grants, readonly_role, test_engine):
    with test_engine.begin() as conn:
        assert_test_database(conn)
        conn.exec_driver_sql(f'GRANT INSERT, UPDATE ON public.customers, public.alembic_version TO "{readonly_role.name}"')
        conn.exec_driver_sql(f'GRANT USAGE ON SEQUENCE public.customers_id_seq TO "{readonly_role.name}"')
        conn.exec_driver_sql(f'ALTER ROLE "{readonly_role.name}" CONNECTION LIMIT 50')
    assert privilege_snapshot(test_engine, readonly_role.name) != EXPECTED_SNAPSHOT

    apply_readonly_role_script(test_engine, readonly_role.name)
    apply_readonly_role_script(test_engine, readonly_role.name)

    assert privilege_snapshot(test_engine, readonly_role.name) == EXPECTED_SNAPSHOT
    assert scalar(test_engine, "SELECT rolconnlimit FROM pg_catalog.pg_roles WHERE rolname = :r",
                  r=readonly_role.name) == 5


def test_script_refuses_invalid_role_names(readonly_grants, test_engine):
    with pytest.raises((ProgrammingError, InternalError), match="plain lower-case identifier"):
        apply_readonly_role_script(test_engine, 'x"; DROP TABLE public.customers; --')
    assert scalar(test_engine, "SELECT pg_catalog.to_regclass('public.customers') IS NOT NULL")


def test_script_refuses_an_existing_role_with_memberships(readonly_grants, test_engine, readonly_role):
    member = f"{readonly_role.name}_m"
    group = f"{readonly_role.name}_g"
    try:
        with test_engine.begin() as conn:
            assert_test_database(conn)
            conn.exec_driver_sql(f'CREATE ROLE "{group}" NOLOGIN')
            conn.exec_driver_sql(f'CREATE ROLE "{member}" NOLOGIN IN ROLE "{group}"')

        with pytest.raises((ProgrammingError, InternalError), match="member of other roles"):
            apply_readonly_role_script(test_engine, member)

        # Untouched: still NOLOGIN, still a member, no grants.
        assert scalar(test_engine, "SELECT rolcanlogin FROM pg_catalog.pg_roles WHERE rolname = :r", r=member) is False
        assert privilege_snapshot(test_engine, member)["relations"] == set()
    finally:
        drop_test_role(test_engine, member)
        drop_test_role(test_engine, group)
