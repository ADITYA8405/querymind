"""Alembic migrations, run only against querymind_test.

env.py uses a connection passed in config.attributes["connection"] when there
is one, so these tests never build the owner engine themselves. Every run
first checks, on that connection, that it is the guarded test database.
"""

from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import text

from app.models import Base
from app.models.internal import INTERNAL_SCHEMA, InternalBase
from tests.conftest import assert_test_database

ROOT = Path(__file__).resolve().parents[1]
BASE_REVISION = "6c32941b52bc"
APPROVALS_REVISION = "0fb1e3f7d734"
HEAD_REVISION = "b7d2e4a91c3f"
INTERNAL_TABLES = {"query_approvals", "users", "user_sessions", "login_throttle"}
APP_TABLES = {"customers", "order_items", "orders", "payments", "products", "reviews"}


@pytest.fixture
def alembic_config():
    cfg = Config()  # no ini file: env.py leaves the test run's logging alone
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    return cfg


@pytest.fixture
def empty_test_database(test_engine):
    """querymind_test without any application or internal objects."""

    def clear():
        InternalBase.metadata.drop_all(test_engine)
        Base.metadata.drop_all(test_engine)
        with test_engine.begin() as conn:
            assert_test_database(conn)
            conn.exec_driver_sql("DROP TABLE IF EXISTS public.alembic_version")
            conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{INTERNAL_SCHEMA}"')

    clear()
    yield test_engine
    clear()  # later tests rebuild what they need through session_factory


def migrate(cfg, engine, action, revision):
    with engine.begin() as conn:
        assert_test_database(conn)
        cfg.attributes["connection"] = conn
        getattr(command, action)(cfg, revision)


def current_revision(engine):
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def tables_in(engine, schema):
    with engine.connect() as conn:
        return set(conn.scalars(text(
            "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = :s"), {"s": schema}))


def schema_exists(engine, schema):
    with engine.connect() as conn:
        return conn.scalar(text("SELECT to_regnamespace(:s) IS NOT NULL"), {"s": schema})


def test_upgrade_creates_internal_schema_matching_the_models(alembic_config, empty_test_database):
    engine = empty_test_database
    migrate(alembic_config, engine, "upgrade", "head")

    assert current_revision(engine) == HEAD_REVISION
    assert tables_in(engine, "public") == APP_TABLES | {"alembic_version"}
    assert tables_in(engine, INTERNAL_SCHEMA) == INTERNAL_TABLES

    with engine.connect() as conn:
        context = MigrationContext.configure(conn, opts={
            "include_schemas": True,
            "include_name": lambda name, type_, parents: type_ != "schema" or name in {None, "public", INTERNAL_SCHEMA},
        })
        diffs = compare_metadata(context, [Base.metadata, InternalBase.metadata])
    assert diffs == []

    with engine.connect() as conn:
        # No privileges for PUBLIC (grantee 0) on the internal schema.
        public_privileges = conn.scalar(text(
            "SELECT count(*) FROM pg_catalog.pg_namespace n "
            "CROSS JOIN LATERAL pg_catalog.aclexplode(n.nspacl) a WHERE n.nspname = :s AND a.grantee = 0"
        ), {"s": INTERNAL_SCHEMA})
        assert public_privileges == 0
        assert conn.scalar(text("SELECT has_schema_privilege('public', :s, 'USAGE')"), {"s": INTERNAL_SCHEMA}) is False


def test_downgrade_removes_only_the_internal_schema_and_round_trips(alembic_config, empty_test_database):
    engine = empty_test_database
    migrate(alembic_config, engine, "upgrade", "head")

    migrate(alembic_config, engine, "downgrade", BASE_REVISION)
    assert current_revision(engine) == BASE_REVISION
    assert not schema_exists(engine, INTERNAL_SCHEMA)
    assert tables_in(engine, "public") == APP_TABLES | {"alembic_version"}

    migrate(alembic_config, engine, "upgrade", "head")
    assert current_revision(engine) == HEAD_REVISION
    assert tables_in(engine, INTERNAL_SCHEMA) == INTERNAL_TABLES

    migrate(alembic_config, engine, "downgrade", "base")
    assert current_revision(engine) is None
    assert not schema_exists(engine, INTERNAL_SCHEMA)
    assert tables_in(engine, "public") == {"alembic_version"}


def test_migration_chain_is_linear():
    from alembic.script import ScriptDirectory

    cfg = Config()
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    script = ScriptDirectory.from_config(cfg)
    assert script.get_heads() == [HEAD_REVISION]
    assert script.get_revision(HEAD_REVISION).down_revision == APPROVALS_REVISION
    assert script.get_revision(APPROVALS_REVISION).down_revision == BASE_REVISION


# ------------------------------------------------------------ b7d2e4a91c3f: authentication and ownership


def test_upgrade_deletes_pre_authentication_approvals_and_requires_an_owner(alembic_config, empty_test_database):
    engine = empty_test_database
    migrate(alembic_config, engine, "upgrade", APPROVALS_REVISION)
    with engine.begin() as conn:
        assert_test_database(conn)
        for status, consumed in (("pending", None), ("succeeded", "now()")):
            conn.exec_driver_sql(
                "INSERT INTO querymind_internal.query_approvals (id, nonce, sql, row_limit, tables, limit_adjusted,"
                " question, explanation, expires_at, consumed_at, status) VALUES (gen_random_uuid(),"
                f" md5(random()::text), 'SELECT 1', 10, ARRAY['customers'], false, 'q', 'e',"
                f" now() + interval '10 minutes', {consumed or 'NULL'}, '{status}')")

    migrate(alembic_config, engine, "upgrade", "head")

    with engine.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM querymind_internal.query_approvals")) == 0
        nullable, = conn.execute(text(
            "SELECT is_nullable FROM information_schema.columns WHERE table_schema = :s "
            "AND table_name = 'query_approvals' AND column_name = 'user_id'"), {"s": INTERNAL_SCHEMA}).one()
        assert nullable == "NO"
        fk = conn.execute(text(
            "SELECT confdeltype, confrelid::regclass::text FROM pg_constraint "
            "WHERE conname = 'fk_query_approvals_user_id_users'")).one()
        assert tuple(fk) == ("r", "querymind_internal.users")  # ON DELETE RESTRICT
        triggers = conn.scalars(text(
            "SELECT tgname FROM pg_trigger WHERE tgrelid = 'querymind_internal.query_approvals'::regclass "
            "AND NOT tgisinternal")).all()
        assert triggers == ["query_approvals_guard"]


def test_new_tables_grant_nothing_to_public(alembic_config, empty_test_database):
    engine = empty_test_database
    migrate(alembic_config, engine, "upgrade", "head")
    with engine.connect() as conn:
        for table in ("users", "user_sessions", "login_throttle", "query_approvals"):
            acl = conn.scalar(text(
                "SELECT count(*) FROM pg_class c CROSS JOIN LATERAL aclexplode(c.relacl) a "
                "WHERE c.oid = to_regclass(:t) AND a.grantee = 0"), {"t": f"{INTERNAL_SCHEMA}.{table}"})
            assert acl == 0, table
        assert conn.scalar(text(
            "SELECT has_function_privilege('public', 'querymind_internal.query_approvals_guard()', 'EXECUTE')"
        )) is False


def test_guard_trigger_matches_the_models(alembic_config, empty_test_database, test_engine):
    """The migration's copy of the guard SQL and the models' copy (used by the
    test fixtures' create_all) produce the same function."""
    from app.models.internal import APPROVAL_GUARD_FUNCTION_SQL, APPROVAL_GUARD_TRIGGER_SQL

    engine = empty_test_database
    migrate(alembic_config, engine, "upgrade", "head")
    definition = "SELECT pg_get_functiondef('querymind_internal.query_approvals_guard'::regproc)"
    trigger = ("SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE tgname = 'query_approvals_guard'")
    with engine.connect() as conn:
        migrated = conn.scalar(text(definition)), conn.scalar(text(trigger))
    with engine.begin() as conn:
        assert_test_database(conn)
        conn.exec_driver_sql(APPROVAL_GUARD_FUNCTION_SQL)  # CREATE OR REPLACE with the models' text
        conn.exec_driver_sql("DROP TRIGGER query_approvals_guard ON querymind_internal.query_approvals")
        conn.exec_driver_sql(APPROVAL_GUARD_TRIGGER_SQL)
    with engine.connect() as conn:
        assert (conn.scalar(text(definition)), conn.scalar(text(trigger))) == migrated


def test_downgrade_of_authentication_keeps_the_approvals_table(alembic_config, empty_test_database):
    engine = empty_test_database
    migrate(alembic_config, engine, "upgrade", "head")
    migrate(alembic_config, engine, "downgrade", APPROVALS_REVISION)
    assert current_revision(engine) == APPROVALS_REVISION
    assert tables_in(engine, INTERNAL_SCHEMA) == {"query_approvals"}
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT to_regproc('querymind_internal.query_approvals_guard')")) is None
        assert conn.scalar(text(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = :s "
            "AND table_name = 'query_approvals' AND column_name = 'user_id'"), {"s": INTERNAL_SCHEMA}) == 0
    migrate(alembic_config, engine, "upgrade", "head")
    assert tables_in(engine, INTERNAL_SCHEMA) == INTERNAL_TABLES
