"""Test database setup.

Tests run against a separate PostgreSQL database, never the development one:
by default the dev database name with "_test" appended, on the same server
(override with TEST_DATABASE_URL). It is created if missing, its tables are
rebuilt before every test, and it is dropped afterwards if this run created it.

Tests administer that database as the PostgreSQL administrator (DB_USER /
DB_PASSWORD), which may create throwaway roles there. The application's
runtime and owner settings are never used to reach a database from tests.

Redis: tests use an in-process fake (fake_redis). Only
tests/test_celery_integration.py talks to a real server, a throwaway one named
by TEST_REDIS_PORT, and is skipped without it. The development Redis is never
used: the settings below replace REDIS_* before the application reads them.

A test whose service is missing is skipped on a developer's machine but fails
in CI (missing_service), so CI cannot pass without having run it.
"""

import functools
import os
import secrets
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

load_dotenv()  # for a development REDIS_PORT set there
DEV_REDIS_PORTS = {"6380", os.getenv("REDIS_PORT")}  # docker-compose.yml, or configured
TEST_REDIS_PORT = os.getenv("TEST_REDIS_PORT") or None
if TEST_REDIS_PORT and TEST_REDIS_PORT in DEV_REDIS_PORTS:
    pytest.exit("Refusing to run tests: TEST_REDIS_PORT must not be the development Redis.", returncode=2)
# Without a test server: port 1, where nothing listens.
os.environ.update(REDIS_HOST="127.0.0.1", REDIS_PORT=TEST_REDIS_PORT or "1", REDIS_PASSWORD="")

from app.core import config  # noqa: E402
from app.models import Base  # noqa: E402
from app.models.internal import INTERNAL_SCHEMA, InternalBase  # noqa: E402


def missing_service(reason: str):
    """Skip the test, or fail it in CI (GitHub Actions sets CI=true)."""
    if os.getenv("CI"):
        pytest.fail(f"Required in CI, where no test may be skipped: {reason}", pytrace=False)
    pytest.skip(reason)


def _admin_url() -> URL:
    """The development server as the PostgreSQL administrator (DB_USER)."""
    return config.build_database_url(
        user=os.getenv("DB_USER") or None,
        password=os.getenv("DB_PASSWORD") or None,
        host=os.getenv("DB_HOST") or None,
        port=os.getenv("DB_PORT") or None,
        database=os.getenv("DB_NAME") or None,
        user_setting="DB_USER",
        password_setting="DB_PASSWORD",
    )


def _dev_location() -> tuple:
    dev = _admin_url()
    return dev.host, dev.port, dev.database


# Captured once: tests may change DB_* in the environment, the guard may not move.
_DEV_HOST, _DEV_PORT, DEV_DATABASE = _dev_location()


def _test_database_url() -> URL:
    override = os.getenv("TEST_DATABASE_URL")
    url = make_url(override) if override else _admin_url().set(database=f"{DEV_DATABASE}_test")

    same_as_dev = (url.host, url.port, url.database) == (_DEV_HOST, _DEV_PORT, DEV_DATABASE)
    if same_as_dev or not (url.database or "").endswith("_test"):
        pytest.exit(
            "Refusing to run tests: the test database must be separate from the "
            "development database and its name must end in '_test'.",
            returncode=2,
        )
    return url


@pytest.fixture(autouse=True)
def no_real_gemini_calls(monkeypatch):
    """No test may use the real Gemini key or reach the network.

    The key loaded from the environment is blanked, and real HTTP transports
    refuse to send. Tests that exercise the SDK inject an httpx2.MockTransport,
    which this does not affect.
    """
    from app.core import config

    monkeypatch.setattr(config, "GEMINI_API_KEY", None)
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    def refuse(*args, **kwargs):
        raise AssertionError("tests must not make real HTTP requests")

    import httpx2

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", refuse)


@pytest.fixture
def fake_redis():
    """An empty in-process Redis, configured like app/services/proposal_jobs.py get_redis()."""
    import fakeredis

    return fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)


def _refuse_development_database(dialect, conn_rec, cargs, cparams):
    if cparams.get("dbname") == DEV_DATABASE:
        raise AssertionError("tests must not connect to the development database")


@pytest.fixture(autouse=True)
def no_development_database_connections():
    """No engine, of any kind, may connect to the development database during
    tests: the app's runtime engine, the owner engine, the query engine or one
    built by a test. Only the test and maintenance databases are reachable."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    event.listen(Engine, "do_connect", _refuse_development_database)
    yield
    event.remove(Engine, "do_connect", _refuse_development_database)


# --------------------------------------------------------------------------
# Authentication: test settings, users and a browser-like client
# --------------------------------------------------------------------------
# Every test runs with its own random QUERYMIND_AUTH_SECRET and the HTTPS
# origin below (production cookie mode), never with values from .env.

TEST_ORIGIN = "https://testserver"
TEST_PASSWORD = "correct horse battery staple"  # 28 characters, meets the policy


@pytest.fixture(autouse=True)
def test_auth_settings(monkeypatch):
    from app.auth.web import get_auth_settings

    monkeypatch.setenv("QUERYMIND_PUBLIC_ORIGIN", TEST_ORIGIN)
    monkeypatch.setenv("QUERYMIND_AUTH_SECRET", secrets.token_urlsafe(48))
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    for name in ("SESSION_IDLE_MINUTES", "SESSION_ABSOLUTE_HOURS"):
        monkeypatch.delenv(name, raising=False)
    get_auth_settings.cache_clear()
    yield
    get_auth_settings.cache_clear()


def browser_client(app, origin: str = TEST_ORIGIN):
    """A TestClient that behaves like the QueryMind page: it sends the page's
    Origin on every unsafe request and, once signed in, the CSRF token."""
    from fastapi.testclient import TestClient

    class BrowserClient(TestClient):
        csrf_token: str | None = None

        def request(self, method, url, *args, headers=None, **kwargs):
            headers = dict(headers or {})
            if method.upper() not in ("GET", "HEAD", "OPTIONS"):
                headers.setdefault("Origin", origin)
                if self.csrf_token:
                    headers.setdefault("X-CSRF-Token", self.csrf_token)
            return super().request(method, url, *args, headers=headers, **kwargs)

        def login(self, email, password=TEST_PASSWORD):
            response = self.post("/auth/login", json={"email": email, "password": password})
            if response.status_code == 200:
                self.csrf_token = response.json()["csrf_token"]
            return response

    return BrowserClient(app, base_url=origin)


@functools.cache
def _test_password_hash() -> str:
    from app.auth.passwords import hash_password

    return hash_password(TEST_PASSWORD)


def insert_user(session_factory, email: str = "alice@example.com", *, active: bool = True,
                display_name: str | None = None):
    """A user with TEST_PASSWORD (hashed once per run), straight into the test
    database. Returns its id."""
    from sqlalchemy import insert

    from app.models.internal import User

    user_id = uuid.uuid4()
    with session_factory() as session, session.begin():
        session.execute(insert(User).values(
            id=user_id, email=email, password_hash=_test_password_hash(), is_active=active,
            display_name=display_name))
    return user_id


@pytest.fixture
def auth_on_test_database(session_factory):
    """Sign-in endpoints backed by the test database (as the test administrator)."""
    from app.auth.service import AuthService
    from app.auth.web import get_auth_service, get_auth_settings
    from app.main import app

    from app.api.routes.ui import ui_auth_service

    def service():
        return AuthService(session_factory, get_auth_settings())

    app.dependency_overrides[get_auth_service] = service
    app.dependency_overrides[ui_auth_service] = service
    yield session_factory
    app.dependency_overrides.pop(get_auth_service, None)
    app.dependency_overrides.pop(ui_auth_service, None)


@pytest.fixture
def approval_secret(monkeypatch):
    """A fresh random signing secret for this test; never printed."""
    from app.core import config

    secret = secrets.token_urlsafe(48)
    monkeypatch.setattr(config, "QUERY_APPROVAL_SECRET", secret)
    return secret


@pytest.fixture(scope="session")
def test_engine():
    url = _test_database_url()
    # CREATE/DROP DATABASE cannot run inside a transaction, hence AUTOCOMMIT,
    # connected to the server's maintenance database.
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            exists = conn.scalar(
                text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": url.database}
            )
            if not exists:
                conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    except OperationalError as exc:
        admin.dispose()
        missing_service(f"PostgreSQL is not reachable for tests: {type(exc).__name__}")

    engine = create_engine(url)
    yield engine
    engine.dispose()

    if not exists:  # only drop what this run created
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
    admin.dispose()


@pytest.fixture
def session_factory(test_engine):
    """A fresh, empty schema for each test, built from the models' metadata:
    the application tables and QueryMind's internal tables (own schema)."""
    with test_engine.begin() as conn:
        assert_test_database(conn)
        conn.exec_driver_sql(f'CREATE SCHEMA IF NOT EXISTS "{INTERNAL_SCHEMA}"')
    InternalBase.metadata.drop_all(test_engine)
    Base.metadata.drop_all(test_engine)
    Base.metadata.create_all(test_engine)
    InternalBase.metadata.create_all(test_engine)
    return sessionmaker(bind=test_engine, autocommit=False, autoflush=False)


# --------------------------------------------------------------------------
# Read-only query role (scripts/readonly_role.sql), test database only
# --------------------------------------------------------------------------
# Roles are server-wide, so the test role has a unique random name, a random
# password that is never printed, and is dropped when the module finishes.
# Every role or privilege change first checks, on the very connection that
# will run it, that it is connected to the guarded test database.

ROOT_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT_DIR / "scripts"
READONLY_ROLE_SCRIPT = SCRIPTS_DIR / "readonly_role.sql"
APP_ROLE_SCRIPT = SCRIPTS_DIR / "app_role.sql"
OWNER_ROLE_SCRIPT = SCRIPTS_DIR / "owner_role.sql"
_SCRIPT_SQL_MARKER = "-- ---- everything below is plain SQL"


def assert_test_database(conn) -> None:
    """Stop the whole run unless `conn` is connected to the guarded test database."""
    expected = _test_database_url()
    current = conn.scalar(text("SELECT pg_catalog.current_database()"))
    url = conn.engine.url
    if not (
        current == expected.database
        and current.endswith("_test")
        and current != DEV_DATABASE
        and (url.host, url.port, current) != (_DEV_HOST, _DEV_PORT, DEV_DATABASE)
    ):
        pytest.exit("Refusing to change roles or privileges outside the test database.", returncode=2)


def role_script_sql(script: Path) -> str:
    """The plain-SQL part of a role script (after its psql-only header)."""
    text_ = script.read_text()
    return text_[text_.index(_SCRIPT_SQL_MARKER):]


def readonly_role_setup_sql() -> str:
    return role_script_sql(READONLY_ROLE_SCRIPT)


def apply_role_script(engine, script: Path, setting: str, role: str) -> None:
    """Run a role script for `role` against the test database, exactly as psql
    would after its header sets the querymind.<setting> variable."""
    with engine.begin() as conn:
        assert_test_database(conn)
        conn.execute(text("SELECT pg_catalog.set_config(:name, :role, true)"),
                     {"name": f"querymind.{setting}", "role": role})
        # no_parameters: the script's format('%I') must reach the server verbatim.
        conn.execution_options(no_parameters=True).exec_driver_sql(role_script_sql(script))


def apply_readonly_role_script(engine, role: str) -> None:
    apply_role_script(engine, READONLY_ROLE_SCRIPT, "ro_role", role)


def set_test_role_password(engine, role: str) -> str:
    """A random password for a throwaway role, hashed client-side like psql's
    \\password (the plain password is never sent). Never printed."""
    password = secrets.token_urlsafe(24)
    with engine.begin() as conn:
        assert_test_database(conn)
        pgconn = conn.connection.driver_connection.pgconn
        hashed = pgconn.encrypt_password(password.encode(), role.encode(), b"scram-sha-256").decode()
        assert "'" not in hashed
        conn.exec_driver_sql(f"ALTER ROLE \"{role}\" PASSWORD '{hashed}'")
    return password


def create_alembic_version_table(engine) -> None:
    """Not in the models' metadata, but present in real databases: the role must not see it."""
    with engine.begin() as conn:
        assert_test_database(conn)
        conn.exec_driver_sql(
            "CREATE TABLE IF NOT EXISTS public.alembic_version "
            "(version_num varchar(32) NOT NULL PRIMARY KEY)"
        )


@dataclass(frozen=True)
class ReadonlyRole:
    name: str
    url: URL  # test database, as this role; holds the password, never print it


def drop_test_role(engine, role: str) -> None:
    """Remove a throwaway role. Anything it owns in the test database is first
    handed to the administrator (so shared test tables survive), then its
    remaining grants are dropped with it."""
    with engine.connect() as conn:
        conn = conn.execution_options(isolation_level="AUTOCOMMIT")
        assert_test_database(conn)
        exists = conn.scalar(text("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = :r"), {"r": role})
        if exists:
            conn.exec_driver_sql(f'REASSIGN OWNED BY "{role}" TO CURRENT_USER')
            conn.exec_driver_sql(f'DROP OWNED BY "{role}"')  # its grants in the test database
            conn.exec_driver_sql(f'DROP ROLE "{role}"')


@pytest.fixture(scope="module")
def readonly_role(test_engine):
    """A throwaway query role in the test database, set up by the real script."""
    name = f"querymind_ro_test_{secrets.token_hex(4)}"
    Base.metadata.create_all(test_engine)
    create_alembic_version_table(test_engine)
    try:
        apply_readonly_role_script(test_engine, name)
        password = set_test_role_password(test_engine, name)
        yield ReadonlyRole(name=name, url=test_engine.url.set(username=name, password=password))
    finally:
        drop_test_role(test_engine, name)


@pytest.fixture
def readonly_grants(session_factory, readonly_role, test_engine):
    """Fresh tables (session_factory drops and recreates them, which drops their
    grants), then the role's grants reapplied by the same script."""
    create_alembic_version_table(test_engine)
    apply_readonly_role_script(test_engine, readonly_role.name)
    return session_factory
