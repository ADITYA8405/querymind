"""The runtime and owner roles (scripts/app_role.sql, scripts/owner_role.sql),
on the isolated test database only.

Throwaway roles with random names and passwords are created for this module
and always dropped afterwards (anything the owner owns is handed back to the
test administrator first). Every role or privilege change runs on a
connection that was checked to be the guarded test database.

The flow mirrors a real setup: owner script -> Alembic migrations as the owner
-> app script -> the application's approval workflow as the runtime role.
"""

import contextlib
import secrets
import threading
from dataclasses import dataclass

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app.database import session as db_session
from app.database.session import UnsafeDatabaseRoleError, UnsafeOwnerRoleError, create_app_engine
from app.models import Base
from app.models.internal import INTERNAL_SCHEMA, InternalBase
from app.auth.service import AuthService, InvalidCredentialsError, TooManyAttemptsError
from app.auth.web import get_auth_settings
from app.services.approval_service import ApprovalAlreadyUsedError, ApprovalService, InvalidApprovalError
from app.services.sql_validator import SqlValidator
from tests.conftest import (
    APP_ROLE_SCRIPT,
    OWNER_ROLE_SCRIPT,
    READONLY_ROLE_SCRIPT,
    ROOT_DIR,
    TEST_PASSWORD,
    apply_role_script,
    assert_test_database,
    browser_client,
    drop_test_role,
    apply_readonly_role_script,
    insert_user,
    role_script_sql,
    set_test_role_password,
)

APP_TABLES = ["customers", "order_items", "orders", "payments", "products", "reviews"]
APPROVALS = f"{INTERNAL_SCHEMA}.query_approvals"
INSERTABLE = {"id", "user_id", "nonce", "sql", "row_limit", "tables", "limit_adjusted", "question", "explanation", "expires_at"}
UPDATABLE = {"consumed_at", "status", "error_code", "row_count", "finished_at"}
ALL_COLUMNS = INSERTABLE | UPDATABLE | {"created_at"}
INSUFFICIENT_PRIVILEGE = "42501"


@dataclass(frozen=True)
class Roles:
    owner: str
    owner_url: URL  # holds a password: never print
    app: str
    app_url: URL  # holds a password: never print
    unrelated_schema: str


def admin_exec(test_engine, *statements, **params):
    with test_engine.begin() as conn:
        assert_test_database(conn)
        for statement in statements:
            conn.execute(text(statement), params)


def clear_database(test_engine):
    InternalBase.metadata.drop_all(test_engine)
    Base.metadata.drop_all(test_engine)
    with test_engine.begin() as conn:
        assert_test_database(conn)
        conn.exec_driver_sql("DROP TABLE IF EXISTS public.alembic_version")
        conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{INTERNAL_SCHEMA}"')


def alembic_config():
    cfg = Config()  # no ini file: leaves the test run's logging alone
    cfg.set_main_option("script_location", str(ROOT_DIR / "migrations"))
    return cfg


@contextlib.contextmanager
def owner_settings(owner_url: URL):
    """OWNER_DB_* (and the database location) pointed at the test database."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("OWNER_DB_USER", owner_url.username)
        mp.setenv("OWNER_DB_PASSWORD", owner_url.password)
        mp.setenv("DB_HOST", owner_url.host)
        mp.setenv("DB_PORT", str(owner_url.port))
        mp.setenv("DB_NAME", owner_url.database)
        mp.delenv("APP_DB_USER", raising=False)
        mp.delenv("QUERY_DB_USER", raising=False)
        yield


def migrate_as_owner(owner_url: URL, action: str, revision: str):
    """Runs Alembic exactly as `alembic upgrade` would: env.py builds the owner
    engine from OWNER_DB_* (pointed at the test database here)."""
    with owner_settings(owner_url):
        getattr(command, action)(alembic_config(), revision)


@pytest.fixture(scope="module")
def roles(test_engine):
    suffix = secrets.token_hex(4)
    owner, app = f"querymind_owner_test_{suffix}", f"querymind_app_test_{suffix}"
    unrelated = f"qm_unrelated_{suffix}"
    try:
        clear_database(test_engine)
        apply_role_script(test_engine, OWNER_ROLE_SCRIPT, "owner_role", owner)
        owner_url = test_engine.url.set(username=owner, password=set_test_role_password(test_engine, owner))
        migrate_as_owner(owner_url, "upgrade", "head")

        apply_role_script(test_engine, APP_ROLE_SCRIPT, "app_role", app)
        app_url = test_engine.url.set(username=app, password=set_test_role_password(test_engine, app))

        # A schema QueryMind knows nothing about; nobody is granted anything on it.
        admin_exec(test_engine, f'CREATE SCHEMA "{unrelated}"',
                   f'CREATE TABLE "{unrelated}".secrets (id int PRIMARY KEY, note text)',
                   f"INSERT INTO \"{unrelated}\".secrets VALUES (1, 'hidden')")
        yield Roles(owner, owner_url, app, app_url, unrelated)
    finally:
        admin_exec(test_engine, f'DROP SCHEMA IF EXISTS "{unrelated}" CASCADE')
        drop_test_role(test_engine, app)
        drop_test_role(test_engine, owner)  # its tables go back to the administrator
        clear_database(test_engine)


@pytest.fixture(scope="module")
def app_engine(roles):
    engine = create_app_engine(roles.app_url)
    yield engine
    engine.dispose()


@pytest.fixture
def app_sessions(app_engine):
    return sessionmaker(bind=app_engine)


@pytest.fixture
def approvals(app_sessions, approval_secret):
    return ApprovalService(app_sessions)


@pytest.fixture(scope="module")
def admin_sessions(roles, test_engine):
    return sessionmaker(bind=test_engine)


@pytest.fixture(scope="module")
def alice(admin_sessions):
    """Accounts are created by the operator; here, as the test administrator."""
    return insert_user(admin_sessions, f"alice-{secrets.token_hex(3)}@example.com")


@pytest.fixture(scope="module")
def bob(admin_sessions):
    return insert_user(admin_sessions, f"bob-{secrets.token_hex(3)}@example.com")


@pytest.fixture(scope="module")
def validated():
    return SqlValidator(max_rows=10).validate("SELECT id, name FROM customers ORDER BY id")


def as_app(app_engine, sql):
    """Run `sql` as the runtime role inside a transaction that is rolled back."""
    with app_engine.connect() as conn:
        try:
            return conn.exec_driver_sql(sql).fetchall() if sql.lstrip().upper().startswith("SELECT") \
                else conn.exec_driver_sql(sql)
        finally:
            conn.rollback()


def sqlstate(app_engine, sql) -> str | None:
    try:
        as_app(app_engine, sql)
    except DBAPIError as exc:
        return getattr(exc.orig, "sqlstate", None)
    return None


def scalar(test_engine, sql, **params):
    with test_engine.connect() as conn:
        return conn.execute(text(sql), params).scalar()


# ------------------------------------------------------------ role attributes


def test_runtime_role_has_no_elevated_attributes(roles, test_engine):
    with test_engine.connect() as conn:
        row = conn.execute(text(
            "SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls, rolinherit, rolcanlogin,"
            " rolconnlimit, (SELECT count(*) FROM pg_auth_members m WHERE m.member = r.oid) AS memberships"
            " FROM pg_roles r WHERE rolname = :r"), {"r": roles.app}).one()
    assert row == (False, False, False, False, False, False, True, 20, 0)


def test_runtime_role_owns_nothing_and_cannot_act_as_owner(roles, test_engine):
    assert scalar(test_engine, "SELECT count(*) FROM pg_shdepend d JOIN pg_roles r ON r.oid = d.refobjid "
                               "WHERE r.rolname = :r AND d.deptype = 'o'", r=roles.app) == 0
    assert scalar(test_engine, "SELECT pg_has_role(:a, :o, 'MEMBER')", a=roles.app, o=roles.owner) is False
    owners = scalar(test_engine, "SELECT array_agg(DISTINCT pg_get_userbyid(relowner)) FROM pg_class "
                                 "WHERE relnamespace IN ('public'::regnamespace, 'querymind_internal'::regnamespace) "
                                 "AND relkind = 'r'")
    assert owners == [roles.owner]  # migrations ran as the owner, so it owns every table


def test_runtime_role_session_defaults(app_engine):
    with app_engine.connect() as conn:
        values = conn.exec_driver_sql(
            "SELECT current_setting('search_path'), current_setting('statement_timeout'),"
            " current_setting('lock_timeout'), current_setting('idle_in_transaction_session_timeout'),"
            " current_setting('transaction_timeout'), current_setting('application_name')").one()
    assert tuple(values) == ("pg_catalog", "5s", "5s", "30s", "30s", "querymind-app")


def test_owner_role_attributes(roles, test_engine):
    with test_engine.connect() as conn:
        row = conn.execute(text(
            "SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls, rolinherit, rolconnlimit"
            " FROM pg_roles WHERE rolname = :r"), {"r": roles.owner}).one()
    assert row == (False, False, False, False, False, False, 3)


# ------------------------------------------------------------ approval operations


def test_full_approval_lifecycle_as_the_runtime_role(approvals, validated, app_sessions, alice, bob):
    issued = approvals.issue(validated, user_id=alice, question="Which customers?", explanation="Lists customers.")
    assert approvals.issue(validated, user_id=alice, question="Which customers?", explanation="Lists customers.",
                           approval_id=issued.approval_id) == issued  # a repeated claim needs no extra privilege
    with pytest.raises(InvalidApprovalError):
        approvals.consume(issued.token, user_id=bob)
    consumed = approvals.consume(issued.token, user_id=alice)
    assert (consumed.sql, consumed.row_limit) == (validated.sql, 10)
    with pytest.raises(ApprovalAlreadyUsedError):
        approvals.consume(issued.token, user_id=alice)
    approvals.record_outcome(issued.approval_id, user_id=alice, succeeded=True, row_count=3)
    with app_sessions() as session:
        status, row_count, finished = session.execute(text(
            f"SELECT status, row_count, finished_at IS NOT NULL FROM {APPROVALS} WHERE id = :id"),
            {"id": issued.approval_id}).one()
    assert (status, row_count, finished) == ("succeeded", 3, True)


def test_concurrent_consumption_as_the_runtime_role(approvals, validated, alice):
    issued = approvals.issue(validated, user_id=alice, question="q", explanation="e")
    barrier, outcomes, lock = threading.Barrier(8), [], threading.Lock()

    def attempt():
        barrier.wait()
        try:
            approvals.consume(issued.token, user_id=alice)
            result = "consumed"
        except ApprovalAlreadyUsedError:
            result = "already_used"
        except Exception as exc:  # noqa: BLE001 - reported below
            result = type(exc).__name__
        with lock:
            outcomes.append(result)

    threads = [threading.Thread(target=attempt) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert sorted(outcomes) == ["already_used"] * 7 + ["consumed"]


def test_runtime_role_column_privileges_on_approvals(roles, test_engine):
    def allowed(privilege):
        return {column for column in ALL_COLUMNS
                if scalar(test_engine, "SELECT has_column_privilege(:r, :t, :c, :p)",
                          r=roles.app, t=APPROVALS, c=column, p=privilege)}

    assert allowed("SELECT") == ALL_COLUMNS
    assert allowed("INSERT") == INSERTABLE
    assert allowed("UPDATE") == UPDATABLE
    for privilege in ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN"):
        assert scalar(test_engine, "SELECT has_table_privilege(:r, :t, :p)",
                      r=roles.app, t=APPROVALS, p=privilege) is False, privilege


@pytest.mark.parametrize("statement", [
    f"DELETE FROM {APPROVALS}",
    f"TRUNCATE {APPROVALS}",
    *(f"UPDATE {APPROVALS} SET {column} = {column}" for column in
      ("sql", "nonce", "row_limit", "tables", "expires_at", "question", "explanation", "created_at", "id",
       "limit_adjusted")),
    f"INSERT INTO {APPROVALS} (id, status) VALUES (gen_random_uuid(), 'succeeded')",
    f"INSERT INTO {APPROVALS} (id, consumed_at) VALUES (gen_random_uuid(), now())",
])
def test_runtime_role_cannot_tamper_with_signed_approval_fields(app_engine, statement):
    assert sqlstate(app_engine, statement) == INSUFFICIENT_PRIVILEGE


# ------------------------------------------------------------ application data and other schemas


@pytest.mark.parametrize("table", [*APP_TABLES, "alembic_version"])
@pytest.mark.parametrize("statement", [
    "SELECT * FROM public.{t}",
    "INSERT INTO public.{t} DEFAULT VALUES",
    "UPDATE public.{t} SET id = id",
    "DELETE FROM public.{t}",
    "TRUNCATE public.{t}",
])
def test_runtime_role_cannot_touch_application_data(app_engine, table, statement):
    if table == "alembic_version" and "id = id" in statement:
        statement = "UPDATE public.{t} SET version_num = version_num"
    assert sqlstate(app_engine, statement.format(t=table)) == INSUFFICIENT_PRIVILEGE


@pytest.mark.parametrize("statement", [
    "CREATE TABLE public.qm_probe (id int)",
    f"CREATE TABLE {INTERNAL_SCHEMA}.qm_probe (id int)",
    "CREATE SCHEMA qm_probe_schema",
    "CREATE TEMP TABLE qm_probe (id int)",
])
def test_runtime_role_cannot_create_anything(app_engine, statement):
    assert sqlstate(app_engine, statement) == INSUFFICIENT_PRIVILEGE


def test_runtime_role_cannot_reach_unrelated_schemas(roles, app_engine, test_engine):
    assert sqlstate(app_engine, f'SELECT * FROM "{roles.unrelated_schema}".secrets') == INSUFFICIENT_PRIVILEGE
    usable = scalar(test_engine, "SELECT array_agg(nspname ORDER BY nspname) FROM pg_namespace "
                                 "WHERE has_schema_privilege(:r, oid, 'USAGE')", r=roles.app)
    assert set(usable) <= {"information_schema", "pg_catalog", "public", INTERNAL_SCHEMA}
    assert roles.unrelated_schema not in usable
    assert scalar(test_engine, "SELECT has_database_privilege(:r, current_database(), 'CREATE')"
                               " OR has_database_privilege(:r, current_database(), 'TEMP')", r=roles.app) is False


# ------------------------------------------------------------ the runtime engine's own check


def test_runtime_engine_accepts_the_app_role(app_engine):
    with app_engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT current_user").scalar().startswith("querymind_app_test_")


@pytest.mark.parametrize("who", ["owner", "administrator"])
def test_runtime_engine_refuses_owner_and_superuser(roles, test_engine, who, caplog):
    url = roles.owner_url if who == "owner" else test_engine.url
    engine = create_app_engine(url)
    try:
        with pytest.raises(UnsafeDatabaseRoleError):
            engine.connect()
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()
    expected = "owns QueryMind" if who == "owner" else "prohibited role attributes: SUPERUSER"
    assert expected in caplog.text
    assert (url.password or "") not in caplog.text


def test_app_serves_requests_as_the_runtime_role(roles, monkeypatch, admin_sessions):
    """The real runtime path: settings -> get_engine() -> sign-in -> session
    lookup -> /health/database -> sign-out, all as the runtime role."""
    from app.main import app

    email = f"carol-{secrets.token_hex(3)}@example.com"
    insert_user(admin_sessions, email)
    monkeypatch.setenv("APP_DB_USER", roles.app)
    monkeypatch.setenv("APP_DB_PASSWORD", roles.app_url.password)
    monkeypatch.setenv("DB_NAME", roles.app_url.database)
    monkeypatch.setenv("DB_HOST", roles.app_url.host)
    monkeypatch.setenv("DB_PORT", str(roles.app_url.port))
    db_session.get_engine.cache_clear()
    db_session._runtime_sessionmaker.cache_clear()
    try:
        with browser_client(app) as client:
            assert client.get("/health/database").status_code == 401
            assert client.login(email, "not the password at all").status_code == 401
            assert client.login(email).status_code == 200
            assert client.get("/health/database").json() == {"database": "connected", "status": "healthy"}
            assert client.get("/auth/session").json()["user"]["email"] == email
            assert client.get("/ui").status_code == 200
            assert client.post("/auth/logout").status_code == 204
            assert client.get("/health/database").status_code == 401
        engine = db_session.get_engine()
        assert engine.url.username == roles.app
    finally:
        db_session.get_engine().dispose()
        db_session.get_engine.cache_clear()
        db_session._runtime_sessionmaker.cache_clear()


# ------------------------------------------------------------ authentication tables


USERS = f"{INTERNAL_SCHEMA}.users"
SESSIONS = f"{INTERNAL_SCHEMA}.user_sessions"
THROTTLE = f"{INTERNAL_SCHEMA}.login_throttle"
USER_COLUMNS = {"id", "email", "display_name", "password_hash", "is_active", "password_changed_at",
                "created_at", "updated_at"}
SESSION_COLUMNS = {"id", "user_id", "token_hash", "created_at", "last_seen_at", "expires_at", "revoked_at"}
THROTTLE_COLUMNS = {"key_hash", "window_start", "attempts"}


@pytest.mark.parametrize(("table", "columns", "expected"), [
    (USERS, USER_COLUMNS, {
        "SELECT": {"id", "email", "display_name", "password_hash", "is_active", "password_changed_at"},
        "INSERT": set(), "UPDATE": set(), "REFERENCES": set()}),
    (SESSIONS, SESSION_COLUMNS, {
        "SELECT": SESSION_COLUMNS,
        "INSERT": {"id", "user_id", "token_hash", "last_seen_at", "expires_at"},
        "UPDATE": {"last_seen_at", "revoked_at"}, "REFERENCES": set()}),
    (THROTTLE, THROTTLE_COLUMNS, {
        "SELECT": THROTTLE_COLUMNS, "INSERT": THROTTLE_COLUMNS, "UPDATE": {"window_start", "attempts"},
        "REFERENCES": set()}),
])
def test_runtime_role_column_privileges_on_auth_tables(roles, test_engine, table, columns, expected):
    for privilege, allowed_columns in expected.items():
        allowed = {column for column in columns
                   if scalar(test_engine, "SELECT has_column_privilege(:r, :t, :c, :p)",
                             r=roles.app, t=table, c=column, p=privilege)}
        assert allowed == allowed_columns, (table, privilege)
    for privilege in ("DELETE", "TRUNCATE", "TRIGGER", "MAINTAIN"):
        assert scalar(test_engine, "SELECT has_table_privilege(:r, :t, :p)",
                      r=roles.app, t=table, p=privilege) is False, (table, privilege)


@pytest.mark.parametrize("statement", [
    f"INSERT INTO {USERS} (id, email, password_hash) VALUES (gen_random_uuid(), 'x@example.com', '$argon2id$x')",
    f"UPDATE {USERS} SET password_hash = password_hash",
    f"UPDATE {USERS} SET is_active = true",
    f"UPDATE {USERS} SET email = email",
    f"UPDATE {USERS} SET password_changed_at = now()",
    f"DELETE FROM {USERS}",
    f"SELECT created_at FROM {USERS}",
    f"DELETE FROM {SESSIONS}",
    f"TRUNCATE {SESSIONS}",
    f"UPDATE {SESSIONS} SET user_id = user_id",
    f"UPDATE {SESSIONS} SET token_hash = token_hash",
    f"UPDATE {SESSIONS} SET expires_at = expires_at",
    f"DELETE FROM {THROTTLE}",
    f"TRUNCATE {THROTTLE}",
])
def test_runtime_role_cannot_create_users_change_passwords_or_delete_sessions(app_engine, statement):
    assert sqlstate(app_engine, statement) == INSUFFICIENT_PRIVILEGE


def test_trigger_stops_the_runtime_role_from_resetting_a_used_approval(approvals, validated, app_engine, alice):
    issued = approvals.issue(validated, user_id=alice, question="q", explanation="e")
    approvals.consume(issued.token, user_id=alice)
    reset = (f"UPDATE {APPROVALS} SET consumed_at = NULL, status = 'pending' WHERE id = '{issued.approval_id}'")
    assert sqlstate(app_engine, reset) == "23514"  # it holds UPDATE on both columns; the trigger refuses


def test_sign_in_sessions_and_throttling_work_as_the_runtime_role(app_sessions, admin_sessions):
    email = f"dave-{secrets.token_hex(3)}@example.com"
    insert_user(admin_sessions, email)
    auth = AuthService(app_sessions, get_auth_settings())

    with pytest.raises(InvalidCredentialsError):
        auth.login(email, "a wrong password here", client_address="203.0.113.7")
    first = auth.login(email, TEST_PASSWORD, client_address="203.0.113.7")
    second = auth.login(email, TEST_PASSWORD, client_address="203.0.113.7", presented_token=first.token)
    assert auth.resolve(first.token) is None  # rotated: the presented session was revoked
    assert auth.resolve(second.token).user.email == email
    assert auth.logout(second.token) is True and auth.resolve(second.token) is None

    for _ in range(5):
        with pytest.raises(InvalidCredentialsError):
            auth.login(email, "a wrong password here", client_address="203.0.113.8")
    with pytest.raises(TooManyAttemptsError):
        auth.login(email, TEST_PASSWORD, client_address="203.0.113.9")


def test_runtime_role_sees_no_password_or_token_beyond_what_it_needs(app_engine):
    with app_engine.connect() as conn:
        assert conn.exec_driver_sql(f"SELECT count(*) FROM {SESSIONS} WHERE octet_length(token_hash) = 32").scalar() >= 0
    assert sqlstate(app_engine, f"SELECT * FROM {USERS}") == INSUFFICIENT_PRIVILEGE  # created_at, updated_at: no


# ------------------------------------------------------------ the scripts' own guards


def test_scripts_are_idempotent(roles, test_engine, app_engine):
    apply_role_script(test_engine, OWNER_ROLE_SCRIPT, "owner_role", roles.owner)
    apply_role_script(test_engine, APP_ROLE_SCRIPT, "app_role", roles.app)
    assert sqlstate(app_engine, f"SELECT count(*) FROM {APPROVALS}") is None
    assert sqlstate(app_engine, "DELETE FROM public.customers") == INSUFFICIENT_PRIVILEGE


def test_app_script_refuses_the_current_user(test_engine):
    admin = scalar(test_engine, "SELECT current_user")
    with pytest.raises(DBAPIError, match="current user or database owner"):
        apply_role_script(test_engine, APP_ROLE_SCRIPT, "app_role", admin)


def test_owner_script_refuses_the_current_user(test_engine):
    admin = scalar(test_engine, "SELECT current_user")
    with pytest.raises(DBAPIError, match="current user"):
        apply_role_script(test_engine, OWNER_ROLE_SCRIPT, "owner_role", admin)


def test_app_script_refuses_a_role_that_is_a_member_of_the_owner(roles, test_engine):
    sneaky = f"querymind_app_test_member_{secrets.token_hex(3)}"
    try:
        admin_exec(test_engine, f'CREATE ROLE "{sneaky}" NOLOGIN', f'GRANT "{roles.owner}" TO "{sneaky}"')
        with pytest.raises(DBAPIError, match="member of other roles"):
            apply_role_script(test_engine, APP_ROLE_SCRIPT, "app_role", sneaky)
    finally:
        drop_test_role(test_engine, sneaky)


def test_app_script_refuses_the_read_only_role(roles, test_engine, readonly_role):
    with pytest.raises(DBAPIError, match="read-only query role"):
        apply_role_script(test_engine, APP_ROLE_SCRIPT, "app_role", readonly_role.name)
    assert scalar(test_engine, "SELECT has_schema_privilege(:r, 'querymind_internal', 'USAGE')",
                  r=readonly_role.name) is False


@pytest.mark.parametrize("which", ["app", "readonly"])
def test_owner_script_refuses_the_runtime_and_read_only_roles(roles, test_engine, readonly_role, which):
    role = roles.app if which == "app" else readonly_role.name
    with pytest.raises(DBAPIError, match="runtime or read-only role"):
        apply_role_script(test_engine, OWNER_ROLE_SCRIPT, "owner_role", role)
    assert scalar(test_engine, "SELECT count(*) FROM pg_class WHERE relowner = CAST(:r AS regrole)", r=role) == 0


def snapshot(test_engine, *role_names):
    """Everything the role scripts set: attributes, settings, memberships,
    ownership and every table/column/schema/database/function ACL."""
    with test_engine.connect() as conn:
        return conn.execute(text("""
            SELECT
              (SELECT array_agg(row(rolname, rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin,
                                    rolreplication, rolbypassrls, rolconnlimit, rolconfig)::text ORDER BY rolname)
                 FROM pg_roles WHERE rolname = ANY(:r)),
              (SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member WHERE r.rolname = ANY(:r)),
              (SELECT array_agg(row(c.oid::regclass, pg_get_userbyid(c.relowner), c.relacl)::text ORDER BY c.oid::regclass::text)
                 FROM pg_class c WHERE c.relnamespace IN ('public'::regnamespace, 'querymind_internal'::regnamespace)),
              (SELECT array_agg(row(a.attrelid::regclass, a.attname, a.attacl)::text
                                    ORDER BY a.attrelid::regclass::text, a.attnum)
                 FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
                 WHERE a.attacl IS NOT NULL
                   AND c.relnamespace IN ('public'::regnamespace, 'querymind_internal'::regnamespace)),
              (SELECT array_agg(row(nspname, pg_get_userbyid(nspowner), nspacl)::text ORDER BY nspname)
                 FROM pg_namespace WHERE nspname IN ('public', 'querymind_internal')),
              (SELECT datacl::text FROM pg_database WHERE datname = current_database()),
              (SELECT array_agg(row(p.oid::regprocedure, pg_get_userbyid(p.proowner), p.proacl)::text)
                 FROM pg_proc p WHERE p.pronamespace = 'querymind_internal'::regnamespace)
        """), {"r": list(role_names)}).one()


def refused_without_side_effects(test_engine, script, setting, role) -> str:
    """Run a role script in a transaction that is always rolled back, so a
    refusal is proven without any chance of changing `role` (role names are
    cluster-wide). Returns the error text."""
    with test_engine.connect() as conn:
        transaction = conn.begin()
        try:
            assert_test_database(conn)
            conn.execute(text("SELECT pg_catalog.set_config(:n, :r, true)"), {"n": f"querymind.{setting}", "r": role})
            with pytest.raises(DBAPIError) as info:
                conn.execution_options(no_parameters=True).exec_driver_sql(role_script_sql(script))
        finally:
            transaction.rollback()
    return str(info.value.orig)


def role_rows(test_engine, names):
    with test_engine.connect() as conn:
        return conn.execute(text(
            "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolinherit, rolcanlogin, rolconnlimit, rolconfig,"
            " (SELECT count(*) FROM pg_auth_members m WHERE m.member = r.oid) FROM pg_roles r"
            " WHERE rolname = ANY(:n) ORDER BY rolname"), {"n": list(names)}).all()


@pytest.mark.parametrize("name", ["querymind_app", "querymind_owner"])
def test_readonly_script_refuses_the_runtime_and_owner_role_names(test_engine, name):
    before = role_rows(test_engine, [name])  # these names may be real roles on this server: never touched
    message = refused_without_side_effects(test_engine, READONLY_ROLE_SCRIPT, "ro_role", name)
    assert "QueryMind runtime or owner role name" in message
    assert role_rows(test_engine, [name]) == before


def test_readonly_script_refuses_the_runtime_role_under_another_name(roles, test_engine):
    before = role_rows(test_engine, [roles.app])
    message = refused_without_side_effects(test_engine, READONLY_ROLE_SCRIPT, "ro_role", roles.app)
    assert "grants on querymind_internal tables" in message
    assert role_rows(test_engine, [roles.app]) == before
    assert scalar(test_engine, "SELECT has_table_privilege(:r, 'public.customers', 'SELECT')", r=roles.app) is False


def test_readonly_script_leaves_no_privileges_on_the_internal_schema(roles, test_engine, readonly_role):
    ro = readonly_role.name
    guard = "querymind_internal.query_approvals_guard()"
    admin_exec(test_engine, f'GRANT USAGE, CREATE ON SCHEMA querymind_internal TO "{ro}"',
               f'GRANT EXECUTE ON FUNCTION {guard} TO "{ro}"')
    assert scalar(test_engine, "SELECT has_schema_privilege(:r, 'querymind_internal', 'USAGE')", r=ro) is True
    apply_readonly_role_script(test_engine, ro)

    assert scalar(test_engine, "SELECT has_schema_privilege(:r, 'querymind_internal', 'USAGE')"
                               " OR has_schema_privilege(:r, 'querymind_internal', 'CREATE')", r=ro) is False
    assert scalar(test_engine, f"SELECT has_function_privilege(:r, '{guard}', 'EXECUTE')", r=ro) is False
    assert scalar(test_engine, "SELECT count(*) FROM pg_class c, aclexplode(c.relacl) a WHERE c.relnamespace ="
                               " 'querymind_internal'::regnamespace AND a.grantee = CAST(:r AS regrole)", r=ro) == 0
    # The intended grants and safety settings are unchanged.
    selectable = scalar(test_engine, "SELECT array_agg(c.relname ORDER BY c.relname) FROM pg_class c"
                                     " WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'"
                                     " AND has_table_privilege(:r, c.oid, 'SELECT')", r=ro)
    assert selectable == APP_TABLES
    config = scalar(test_engine, "SELECT rolconfig FROM pg_roles WHERE rolname = :r", r=ro)
    assert {"default_transaction_read_only=on", "search_path=pg_catalog", "temp_file_limit=64MB"} <= set(config)


def test_readonly_script_is_idempotent(roles, test_engine, readonly_role):
    apply_readonly_role_script(test_engine, readonly_role.name)
    first = snapshot(test_engine, readonly_role.name)
    for _ in range(2):
        apply_readonly_role_script(test_engine, readonly_role.name)
        assert snapshot(test_engine, readonly_role.name) == first
    assert first[1] == 0


def test_owner_script_refuses_the_database_owner(roles, test_engine):
    db = scalar(test_engine, "SELECT current_database()")
    previous = scalar(test_engine, "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database()")
    admin_exec(test_engine, f'ALTER DATABASE "{db}" OWNER TO "{roles.owner}"')
    try:
        before = role_rows(test_engine, [roles.owner])
        with pytest.raises(DBAPIError, match="owns database"):
            apply_role_script(test_engine, OWNER_ROLE_SCRIPT, "owner_role", roles.owner)
        assert role_rows(test_engine, [roles.owner]) == before
    finally:
        admin_exec(test_engine, f'ALTER DATABASE "{db}" OWNER TO "{previous}"')
        # Changing the database owner rewrites its ACL; restore the roles' grants.
        apply_role_script(test_engine, OWNER_ROLE_SCRIPT, "owner_role", roles.owner)
        apply_role_script(test_engine, APP_ROLE_SCRIPT, "app_role", roles.app)
    assert owner_connect(roles.owner_url) == roles.owner  # the legitimate owner still works


def test_role_scripts_are_idempotent_down_to_every_acl(roles, test_engine):
    apply_role_script(test_engine, OWNER_ROLE_SCRIPT, "owner_role", roles.owner)
    apply_role_script(test_engine, APP_ROLE_SCRIPT, "app_role", roles.app)
    first = snapshot(test_engine, roles.owner, roles.app)
    for _ in range(2):
        apply_role_script(test_engine, OWNER_ROLE_SCRIPT, "owner_role", roles.owner)
        apply_role_script(test_engine, APP_ROLE_SCRIPT, "app_role", roles.app)
        assert snapshot(test_engine, roles.owner, roles.app) == first
    assert first[1] == 0  # neither role is a member of anything


def test_app_script_refuses_a_role_that_owns_objects(roles, test_engine):
    with pytest.raises(DBAPIError, match="owns database objects"):
        apply_role_script(test_engine, APP_ROLE_SCRIPT, "app_role", roles.owner)


@pytest.mark.parametrize("table", ["users", "user_sessions", "login_throttle"])
def test_app_script_requires_the_auth_tables(roles, test_engine, table):
    admin_exec(test_engine, f"ALTER TABLE {INTERNAL_SCHEMA}.{table} RENAME TO {table}_hidden")
    try:
        with pytest.raises(DBAPIError, match="run migrations first"):
            apply_role_script(test_engine, APP_ROLE_SCRIPT, "app_role", roles.app)
    finally:
        admin_exec(test_engine, f"ALTER TABLE {INTERNAL_SCHEMA}.{table}_hidden RENAME TO {table}")


def test_owner_owns_the_guard_function(roles, test_engine):
    assert scalar(test_engine, "SELECT pg_get_userbyid(proowner) FROM pg_proc "
                               "WHERE oid = 'querymind_internal.query_approvals_guard'::regproc") == roles.owner
    assert scalar(test_engine, "SELECT has_function_privilege(:r, 'querymind_internal.query_approvals_guard()', "
                               "'EXECUTE')", r=roles.app) is False


def test_app_script_requires_migrations(roles, test_engine):
    admin_exec(test_engine, f"ALTER TABLE {APPROVALS} RENAME TO query_approvals_hidden")
    try:
        with pytest.raises(DBAPIError, match="run migrations first"):
            apply_role_script(test_engine, APP_ROLE_SCRIPT, "app_role", roles.app)
    finally:
        admin_exec(test_engine, f"ALTER TABLE {INTERNAL_SCHEMA}.query_approvals_hidden RENAME TO query_approvals")


# ------------------------------------------------------------ role guards: memberships and owner privileges

# Predefined roles that would widen what a QueryMind role can read, write,
# observe or do on the server. (pg_maintain exists from PostgreSQL 17.)
PREDEFINED_ROLES = ["pg_read_all_data", "pg_write_all_data", "pg_monitor", "pg_read_all_settings",
                    "pg_read_all_stats", "pg_stat_scan_tables", "pg_signal_backend", "pg_read_server_files",
                    "pg_write_server_files", "pg_execute_server_program", "pg_checkpoint", "pg_maintain",
                    "pg_create_subscription", "pg_use_reserved_connections"]


def existing_roles(test_engine, names):
    with test_engine.connect() as conn:
        return set(conn.scalars(text("SELECT rolname FROM pg_roles WHERE rolname = ANY(:n)"), {"n": list(names)}))


@contextlib.contextmanager
def granted(test_engine, role, member, option=""):
    """GRANT role TO member for the duration of the block (after setup, as an
    attacker or a careless administrator would)."""
    admin_exec(test_engine, f'GRANT "{role}" TO "{member}" {option}')
    try:
        yield
    finally:
        admin_exec(test_engine, f'REVOKE "{role}" FROM "{member}"')


def runtime_connect(url):
    engine = create_app_engine(url)
    try:
        with engine.connect() as conn:
            return conn.exec_driver_sql("SELECT current_user").scalar()
    finally:
        engine.dispose()


def owner_connect(url):
    with owner_settings(url):
        engine = db_session.create_owner_engine()
    try:
        with engine.connect() as conn:
            return conn.exec_driver_sql("SELECT current_user").scalar()
    finally:
        engine.dispose()


@pytest.mark.parametrize("predefined", PREDEFINED_ROLES)
def test_runtime_guard_refuses_predefined_role_memberships_granted_later(roles, test_engine, predefined, caplog):
    if predefined not in existing_roles(test_engine, [predefined]):
        pytest.skip(f"{predefined} does not exist in this PostgreSQL version")
    assert runtime_connect(roles.app_url) == roles.app  # accepted before
    with granted(test_engine, predefined, roles.app):
        with pytest.raises(UnsafeDatabaseRoleError, match=predefined):
            runtime_connect(roles.app_url)
    assert f"predefined roles {predefined}" in caplog.text
    assert roles.app_url.password not in caplog.text
    assert runtime_connect(roles.app_url) == roles.app  # accepted again once revoked


def test_runtime_guard_refuses_indirect_and_non_inherited_memberships(roles, test_engine):
    middle = f"qm_middle_{secrets.token_hex(3)}"
    try:
        admin_exec(test_engine, f'CREATE ROLE "{middle}" NOLOGIN', f'GRANT pg_read_all_data TO "{middle}"')
        # Through another role: both are reported (the custom one only counted).
        with granted(test_engine, middle, roles.app):
            with pytest.raises(UnsafeDatabaseRoleError, match=r"pg_read_all_data and 1 other role"):
                runtime_connect(roles.app_url)
        # WITH INHERIT FALSE still allows SET ROLE, so it is refused too.
        with granted(test_engine, "pg_write_all_data", roles.app, "WITH INHERIT FALSE"):
            with pytest.raises(UnsafeDatabaseRoleError, match="pg_write_all_data"):
                runtime_connect(roles.app_url)
        # Any unexpected membership at all, even in a harmless-looking role.
        admin_exec(test_engine, f'REVOKE pg_read_all_data FROM "{middle}"')
        with granted(test_engine, middle, roles.app):
            with pytest.raises(UnsafeDatabaseRoleError, match="member of 1 other role"):
                runtime_connect(roles.app_url)
    finally:
        drop_test_role(test_engine, middle)
    assert runtime_connect(roles.app_url) == roles.app


def test_runtime_guard_refuses_membership_before_any_request_is_served(roles, test_engine, monkeypatch):
    """The real app, pointed at a role that gained pg_read_all_data, fails closed."""
    monkeypatch.setenv("APP_DB_USER", roles.app_url.username)
    monkeypatch.setenv("APP_DB_PASSWORD", roles.app_url.password)
    monkeypatch.setenv("DB_HOST", roles.app_url.host)
    monkeypatch.setenv("DB_PORT", str(roles.app_url.port))
    monkeypatch.setenv("DB_NAME", roles.app_url.database)
    db_session.get_engine.cache_clear()
    db_session._runtime_sessionmaker.cache_clear()
    try:
        with granted(test_engine, "pg_read_all_data", roles.app):
            with pytest.raises(UnsafeDatabaseRoleError):
                with db_session.SessionLocal() as session:
                    session.execute(text("SELECT 1"))
    finally:
        db_session.get_engine().dispose()
        db_session.get_engine.cache_clear()
        db_session._runtime_sessionmaker.cache_clear()


def test_owner_engine_accepts_the_owner_role(roles):
    assert owner_connect(roles.owner_url) == roles.owner


@pytest.mark.parametrize("attribute", ["SUPERUSER", "CREATEDB", "CREATEROLE", "REPLICATION", "BYPASSRLS"])
def test_owner_engine_refuses_prohibited_attributes(test_engine, attribute, caplog):
    """Checked on the role actually connected: the name looks like an owner."""
    role = f"querymind_owner_test_bad_{secrets.token_hex(3)}"
    try:
        admin_exec(test_engine, f'CREATE ROLE "{role}" LOGIN {attribute}')
        url = test_engine.url.set(username=role, password=set_test_role_password(test_engine, role))
        with pytest.raises(UnsafeOwnerRoleError, match=attribute):
            owner_connect(url)
        assert url.password not in caplog.text
    finally:
        drop_test_role(test_engine, role)


def test_owner_engine_refuses_the_administrator(test_engine):
    with pytest.raises(UnsafeOwnerRoleError, match="SUPERUSER"):
        owner_connect(test_engine.url)


@pytest.mark.parametrize("predefined", ["pg_read_all_data", "pg_write_all_data", "pg_monitor", "pg_signal_backend"])
def test_owner_engine_refuses_memberships_granted_later(roles, test_engine, predefined):
    with granted(test_engine, predefined, roles.owner):
        with pytest.raises(UnsafeOwnerRoleError, match=predefined):
            owner_connect(roles.owner_url)
    assert owner_connect(roles.owner_url) == roles.owner


def test_owner_engine_refuses_membership_of_a_privileged_role(roles, test_engine):
    powerful = f"qm_powerful_{secrets.token_hex(3)}"
    try:
        admin_exec(test_engine, f'CREATE ROLE "{powerful}" NOLOGIN CREATEROLE CREATEDB')
        with granted(test_engine, powerful, roles.owner):
            with pytest.raises(UnsafeOwnerRoleError, match="1 other role"):
                owner_connect(roles.owner_url)
    finally:
        drop_test_role(test_engine, powerful)


@pytest.mark.parametrize("who", ["owner", "app"])
def test_engines_refuse_a_role_that_owns_the_database(roles, test_engine, who):
    role, url = (roles.owner, roles.owner_url) if who == "owner" else (roles.app, roles.app_url)
    db, previous = scalar(test_engine, "SELECT current_database()"), scalar(
        test_engine, "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database()")
    admin_exec(test_engine, f'ALTER DATABASE "{db}" OWNER TO "{role}"')
    try:
        if who == "owner":
            with pytest.raises(UnsafeOwnerRoleError, match="owns the database"):
                owner_connect(url)
        else:
            with pytest.raises(UnsafeDatabaseRoleError, match="owns the database"):
                runtime_connect(url)
    finally:
        admin_exec(test_engine, f'ALTER DATABASE "{db}" OWNER TO "{previous}"')
        # Changing the database owner rewrites its ACL; restore the roles' grants.
        apply_role_script(test_engine, OWNER_ROLE_SCRIPT, "owner_role", roles.owner)
        apply_role_script(test_engine, APP_ROLE_SCRIPT, "app_role", roles.app)
    assert (owner_connect(url) if who == "owner" else runtime_connect(url)) == role


def test_owner_engine_refuses_an_identity_mismatch(roles, test_engine, monkeypatch):
    from app.core import config

    """The administrator signing in and switching to the owner role."""
    switched = test_engine.url.update_query_dict({"options": f"-c role={roles.owner}"})
    monkeypatch.setattr(config, "owner_database_url", lambda: switched)
    engine = db_session.create_owner_engine()  # the real factory, with the real listener
    try:
        with pytest.raises(UnsafeOwnerRoleError, match="runs as a different role"):
            engine.connect()
    finally:
        engine.dispose()


def test_guards_are_attached_to_the_real_engines(roles, monkeypatch):
    from app.services import query_executor as qe

    app_engine = create_app_engine(roles.app_url)
    with owner_settings(roles.owner_url):
        owner_engine = db_session.create_owner_engine()
    query_engine = qe.create_query_engine(roles.app_url.set(username="querymind_ro_attached_check"))
    try:
        assert event.contains(app_engine, "connect", db_session._refuse_privileged_runtime_role)
        assert event.contains(owner_engine, "connect", db_session._refuse_privileged_owner_role)
        assert event.contains(query_engine, "connect", qe._refuse_privileged_query_role)
    finally:
        for engine in (app_engine, owner_engine, query_engine):
            engine.dispose()


def test_migrations_refuse_a_superuser_owner_and_change_nothing(roles, test_engine):
    before = scalar(test_engine, "SELECT version_num FROM public.alembic_version")
    with pytest.raises(UnsafeOwnerRoleError):
        migrate_as_owner(test_engine.url, "downgrade", "6c32941b52bc")
    assert scalar(test_engine, "SELECT version_num FROM public.alembic_version") == before
    assert scalar(test_engine, "SELECT to_regclass('querymind_internal.users') IS NOT NULL") is True


def test_operator_cli_refuses_a_superuser_owner(roles, test_engine, capsys):
    from app.auth import manage

    with owner_settings(test_engine.url):
        assert manage.main(["purge-expired"]) == 1
    err = capsys.readouterr().err
    assert "OWNER_DB_USER" in err and "SUPERUSER" in err
    assert test_engine.url.password not in err


def test_operator_cli_runs_as_the_owner(roles, capsys):
    from app.auth import manage

    with owner_settings(roles.owner_url):
        assert manage.main(["purge-expired"]) == 0
    assert "Deleted" in capsys.readouterr().out


def test_cleanup_cannot_run_as_the_runtime_role(app_sessions):
    from app.auth import accounts

    with pytest.raises(DBAPIError) as info:
        accounts.purge_expired(app_sessions)
    assert isinstance(info.value.orig, psycopg.errors.InsufficientPrivilege)


def test_cleanup_is_not_reachable_through_the_api():
    import re

    from app.main import app

    paths = set(app.openapi()["paths"])
    assert paths and not any(re.search("purge|cleanup|manage|admin", path) for path in paths)
    sources = [p.read_text() for p in (ROOT_DIR / "app" / "api").rglob("*.py")] + [
        (ROOT_DIR / "app" / "main.py").read_text()]
    for source in sources:
        assert "purge_expired" not in source
        assert not re.search(r"^\s*(from app\.auth import .*\bmanage\b|import app\.auth\.manage|from app\.auth\.manage)",
                             source, re.M)
    with browser_client(app) as client:  # same-origin, so the Origin check is not what refuses it
        for path in ("/auth/purge", "/auth/purge-expired", "/admin/purge-expired", "/purge-expired"):
            assert client.post(path).status_code in (404, 405)


# ------------------------------------------------------------ migrations stay with the owner (keep last)


def test_owner_can_migrate_down_and_up_and_app_grants_must_be_reapplied(roles, test_engine, app_engine):
    migrate_as_owner(roles.owner_url, "downgrade", "6c32941b52bc")
    assert scalar(test_engine, "SELECT to_regnamespace(:s) IS NULL", s=INTERNAL_SCHEMA) is True
    migrate_as_owner(roles.owner_url, "upgrade", "head")

    # A recreated table has no grants: the runtime role is locked out until the
    # script is re-run (fails closed, never silently broader).
    app_engine.dispose()
    assert sqlstate(app_engine, f"SELECT count(*) FROM {APPROVALS}") == INSUFFICIENT_PRIVILEGE
    apply_role_script(test_engine, APP_ROLE_SCRIPT, "app_role", roles.app)
    assert sqlstate(app_engine, f"SELECT count(*) FROM {APPROVALS}") is None


def test_runtime_role_cannot_run_migrations(roles):
    runtime_as_owner = roles.app_url
    with pytest.raises(DBAPIError) as info:
        migrate_as_owner(runtime_as_owner, "downgrade", "6c32941b52bc")
    assert isinstance(info.value.orig, psycopg.errors.InsufficientPrivilege)
