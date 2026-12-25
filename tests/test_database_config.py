"""Database configuration, engine settings and repository hygiene.

No test here opens a database connection: engines are built but never
connected (a do_connect listener stops them first where needed).
"""

import io
import re
import subprocess
from contextlib import redirect_stdout
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool, QueuePool

from tests.conftest import browser_client, missing_service
from app.core import config
from app.core.config import DatabaseConfigError, build_database_url
from app.database import seed
from app.database import session as db_session

ROOT = Path(__file__).resolve().parents[1]
NASTY_PASSWORD = "p@ss:w/rd%#?& =+'\"\\ünï"
ALL_DB_SETTINGS = ["DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD", "APP_DB_USER", "APP_DB_PASSWORD",
                   "OWNER_DB_USER", "OWNER_DB_PASSWORD", "QUERY_DB_USER", "QUERY_DB_PASSWORD"]


@pytest.fixture
def db_env(monkeypatch):
    """A complete, fake three-role configuration (nothing is ever connected)."""
    for name in ALL_DB_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    values = {
        "DB_HOST": "db.internal", "DB_PORT": "5432", "DB_NAME": "querymind",
        "DB_USER": "postgres_admin", "DB_PASSWORD": "admin-secret-value",
        "APP_DB_USER": "querymind_app", "APP_DB_PASSWORD": NASTY_PASSWORD,
        "OWNER_DB_USER": "querymind_owner", "OWNER_DB_PASSWORD": "owner-secret-value",
        "QUERY_DB_USER": "querymind_readonly", "QUERY_DB_PASSWORD": "query-secret-value",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return values


def url_args(**overrides):
    args = dict(user="querymind_app", password="secret", host="localhost", port="5433", database="querymind",
                user_setting="APP_DB_USER", password_setting="APP_DB_PASSWORD")
    return args | overrides


# ------------------------------------------------------------ URL construction


@pytest.mark.parametrize("password", [NASTY_PASSWORD, "a@b", "x:y/z", "100%", "#frag", " spaces ", "ünïcødé"])
def test_special_characters_in_passwords_round_trip(password):
    url = build_database_url(**url_args(password=password))
    rendered = url.render_as_string(hide_password=False)
    parsed = make_url(rendered)
    assert parsed.password == password
    assert (parsed.username, parsed.host, parsed.port, parsed.database) == ("querymind_app", "localhost", 5433, "querymind")
    assert password not in repr(url) and password not in str(url)  # hidden by default


@pytest.mark.parametrize("missing", ["user", "password", "host", "port", "database"])
@pytest.mark.parametrize("empty", [None, "", "   "])
def test_every_part_is_required_and_named(missing, empty):
    setting = {"user": "APP_DB_USER", "password": "APP_DB_PASSWORD", "host": "DB_HOST", "port": "DB_PORT",
               "database": "DB_NAME"}[missing]
    with pytest.raises(DatabaseConfigError, match=f"set {setting}") as info:
        build_database_url(**url_args(**{missing: empty}))
    assert "secret" not in str(info.value)


def test_all_missing_settings_are_listed_together():
    with pytest.raises(DatabaseConfigError) as info:
        build_database_url(**url_args(user=None, password=None, host=None))
    assert "APP_DB_USER, APP_DB_PASSWORD, DB_HOST" in str(info.value)


@pytest.mark.parametrize("port", ["0", "65536", "54x", "-1", "+5432", "5_432", "٥٤٣٢", "5432.0"])
def test_invalid_ports_fail_without_echoing_values(port):
    with pytest.raises(DatabaseConfigError, match="DB_PORT must be a port number") as info:
        build_database_url(**url_args(port=port, password="pw-that-must-not-appear"))
    assert "pw-that-must-not-appear" not in str(info.value)


def test_runtime_url_uses_the_app_role(db_env):
    url = config.runtime_database_url()
    assert url.username == "querymind_app"
    assert url.password == NASTY_PASSWORD
    assert (url.host, url.port, url.database) == ("db.internal", 5432, "querymind")


def test_owner_url_uses_the_owner_role(db_env):
    url = config.owner_database_url()
    assert (url.username, url.password) == ("querymind_owner", "owner-secret-value")


@pytest.mark.parametrize("unset", ["APP_DB_USER", "APP_DB_PASSWORD"])
def test_runtime_url_never_falls_back_to_owner_or_admin(db_env, monkeypatch, unset):
    monkeypatch.delenv(unset)
    with pytest.raises(DatabaseConfigError, match=unset) as info:
        config.runtime_database_url()
    for value in db_env.values():
        if "secret" in value or value == NASTY_PASSWORD:
            assert value not in str(info.value)


def test_owner_url_requires_owner_settings(db_env, monkeypatch):
    monkeypatch.delenv("OWNER_DB_PASSWORD")
    with pytest.raises(DatabaseConfigError, match="OWNER_DB_PASSWORD"):
        config.owner_database_url()


@pytest.mark.parametrize(("same_as", "message"), [
    ("DB_USER", "APP_DB_USER must be a separate role from DB_USER"),
    ("OWNER_DB_USER", "APP_DB_USER must be a separate role from OWNER_DB_USER"),
    ("QUERY_DB_USER", "APP_DB_USER must be a separate role from QUERY_DB_USER"),
])
def test_runtime_role_must_be_separate(db_env, monkeypatch, same_as, message):
    monkeypatch.setenv("APP_DB_USER", db_env[same_as])
    with pytest.raises(DatabaseConfigError, match=message):
        config.runtime_database_url()


@pytest.mark.parametrize("same_as", ["APP_DB_USER", "QUERY_DB_USER"])
def test_owner_role_must_be_separate(db_env, monkeypatch, same_as):
    monkeypatch.setenv("OWNER_DB_USER", db_env[same_as])
    with pytest.raises(DatabaseConfigError, match=f"separate role from {same_as}"):
        config.owner_database_url()


def test_privileged_role_names(db_env):
    assert config.privileged_role_names() == {"querymind_app", "querymind_owner", "postgres_admin"}
    assert "querymind_readonly" not in config.privileged_role_names()


def test_config_has_no_raw_database_url():
    # The old f-string URL is gone; nothing builds a URL by interpolation.
    source = (ROOT / "app" / "core" / "config.py").read_text()
    assert "DATABASE_URL = (" not in source and 'f"postgresql' not in source
    assert not hasattr(config, "DATABASE_URL")


# ------------------------------------------------------------ engines


def test_app_engine_is_hardened():
    engine = db_session.create_app_engine("postgresql+psycopg://querymind_app:pw@db.internal:5432/querymind_probe")
    try:
        assert isinstance(engine.pool, QueuePool)
        assert engine.pool.size() == config.APP_DB_POOL_SIZE == 5
        assert engine.pool._max_overflow == config.APP_DB_MAX_OVERFLOW == 5
        assert engine.pool._timeout == db_session.POOL_TIMEOUT_SECONDS == 10
        assert engine.pool._recycle == db_session.POOL_RECYCLE_SECONDS == 1800
        assert engine.pool._pre_ping is True
        assert engine.hide_parameters is True
        assert event.contains(engine, "connect", db_session._refuse_privileged_runtime_role)
        assert connect_params(engine).items() >= {"connect_timeout": 5, "application_name": "querymind-app"}.items()
    finally:
        engine.dispose()


def test_owner_engine_is_unpooled_and_labelled(db_env, monkeypatch):
    monkeypatch.setenv("DB_NAME", "querymind_probe")  # never the dev name, even unconnected
    engine = db_session.create_owner_engine()
    try:
        assert isinstance(engine.pool, NullPool)
        assert engine.hide_parameters is True
        assert engine.url.username == "querymind_owner"
        assert connect_params(engine).items() >= {"connect_timeout": 5, "application_name": "querymind-owner"}.items()
        assert not event.contains(engine, "connect", db_session._refuse_privileged_runtime_role)
    finally:
        engine.dispose()


class _Captured(Exception):
    pass


def connect_params(engine) -> dict:
    """The parameters the engine would connect with; stops before connecting."""
    seen = {}

    def capture(dialect, conn_rec, cargs, cparams):
        seen.update(cparams)
        raise _Captured

    event.listen(engine, "do_connect", capture)
    try:
        with pytest.raises(_Captured):
            engine.connect()
    finally:
        event.remove(engine, "do_connect", capture)
    seen.pop("password", None)
    return seen


def test_runtime_engine_is_lazy_and_fails_clearly_without_settings(monkeypatch, db_env):
    monkeypatch.delenv("APP_DB_USER")
    db_session.get_engine.cache_clear()
    db_session._runtime_sessionmaker.cache_clear()
    try:
        with pytest.raises(DatabaseConfigError, match="APP_DB_USER"):
            db_session.SessionLocal()
    finally:
        db_session.get_engine.cache_clear()
        db_session._runtime_sessionmaker.cache_clear()


def test_unconfigured_database_is_a_safe_503(monkeypatch, db_env, caplog):
    from app.main import app

    monkeypatch.delenv("APP_DB_PASSWORD")
    db_session.get_engine.cache_clear()
    db_session._runtime_sessionmaker.cache_clear()
    try:
        with browser_client(app) as client:
            # Sign-in is the first thing that needs the database.
            response = client.login("alice@example.com")
    finally:
        db_session.get_engine.cache_clear()
        db_session._runtime_sessionmaker.cache_clear()
    assert response.status_code == 503
    assert response.json() == {"error": {"code": "database_not_configured",
                                         "message": "The database connection is not configured on this server."}}
    assert "APP_DB_PASSWORD" in caplog.text  # the setting is named in the log...
    for value in db_env.values():
        if "secret" in value:
            assert value not in caplog.text and value not in response.text  # ...never a value


# ------------------------------------------------------------ owner-only paths


def test_migrations_offline_need_no_credentials(monkeypatch):
    for name in ALL_DB_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    cfg = Config()
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    out = io.StringIO()
    cfg.stdout = out
    with redirect_stdout(out):
        command.upgrade(cfg, "head", sql=True)
    assert "CREATE TABLE querymind_internal.query_approvals" in out.getvalue()


def test_migrations_online_connect_as_the_owner(monkeypatch):
    env_source = (ROOT / "migrations" / "env.py").read_text()
    assert "create_owner_engine()" in env_source
    assert "runtime_database_url" not in env_source and "get_engine" not in env_source


def test_seed_command_uses_the_owner_connection(monkeypatch):
    calls = []

    def owner_engine():
        calls.append("owner")
        raise _Captured

    monkeypatch.setattr(seed, "create_owner_engine", owner_engine)
    with pytest.raises(_Captured):
        seed.main()
    assert calls == ["owner"]


def test_seed_command_fails_clearly_without_owner_settings(monkeypatch, db_env):
    monkeypatch.delenv("OWNER_DB_USER")
    with pytest.raises(DatabaseConfigError, match="OWNER_DB_USER"):
        seed.main()


# ------------------------------------------------------------ Compose and Git


def _compose_port_entries() -> list[str]:
    lines = (ROOT / "docker-compose.yml").read_text().splitlines()
    entries, in_ports = [], False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("ports:"):
            in_ports = True
            continue
        if in_ports and stripped.startswith("- "):
            entries.append(stripped[2:].strip().strip("'\""))
        elif in_ports and stripped and not stripped.startswith("#"):
            in_ports = False
    return entries


def test_development_ports_are_bound_to_localhost():
    entries = _compose_port_entries()
    assert entries == ["127.0.0.1:5433:5432", "127.0.0.1:6380:6379"]  # PostgreSQL, Redis
    for entry in entries:
        assert re.fullmatch(r"127\.0\.0\.1:\d+:\d+", entry), entry


def _git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=30)


@pytest.fixture(scope="module")
def git_available():
    probe = _git("rev-parse", "--show-toplevel")
    if probe.returncode != 0:
        missing_service("not inside a Git work tree")
    return Path(probe.stdout.strip())


@pytest.mark.parametrize("path", [
    ".env", ".env.local", ".env.production", "prod.env",
    "backups/querymind_20261206T090503Z_pre-phase5.dump", "backups/anything.sql", "backups/nested/x.txt",
    "querymind.dump", "db.pgdump", "db.backup", "dump.sql.gz", "dump.sql.zst", "archive.tar.gz", "old.bak",
    "server.key", "cert.pem",
    ".venv/bin/python", "__pycache__/x.pyc", ".pytest_cache/v", "node_modules/x/index.js", "debug.log",
])
def test_secrets_backups_and_generated_files_are_ignored(git_available, path):
    result = _git("check-ignore", "--no-index", "-v", path)
    assert result.returncode == 0, f"{path} is not ignored"
    source = result.stdout.split(":", 1)[0]
    # The rule comes from QueryMind's own .gitignore, not only from a parent repository.
    assert (git_available / source).resolve() == (ROOT / ".gitignore").resolve(), result.stdout


@pytest.mark.parametrize("path", [
    ".env.example", "scripts/app_role.sql", "scripts/owner_role.sql", "scripts/readonly_role.sql",
    "migrations/versions/0fb1e3f7d734_create_query_approvals.py", "app/static/js/app.js", "package.json",
    "docker-compose.yml",
])
def test_source_files_are_not_ignored(git_available, path):
    assert _git("check-ignore", "--no-index", "-q", path).returncode == 1, f"{path} would be ignored"
