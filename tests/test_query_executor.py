"""QueryExecutor against the test database, as a throwaway read-only role.

Every SQL string here is hand-written by the test; nothing is model-generated.
Most queries are deliberately *forged* ValidatedQuery objects that bypass the
validator, to show that the database role and the read-only transaction hold
on their own.
"""

import contextlib
import secrets
import threading
import time
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.pq import TransactionStatus
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import Pool

from app.core import config
from app.database.seed import seed_database
from app.services import query_executor as qe
from app.services.query_executor import (
    QueryExecutionError,
    QueryExecutionErrorCode,
    QueryExecutor,
    QueryExecutorConfigError,
    QueryResult,
    UnsafeQueryRoleError,
    create_query_engine,
    get_query_executor,
)
from app.services.sql_validator import SqlValidator, ValidatedQuery
from tests.conftest import apply_readonly_role_script, assert_test_database

Code = QueryExecutionErrorCode


def forged(sql: str, row_limit: int = 100) -> ValidatedQuery:
    """A ValidatedQuery that never went through the validator."""
    return ValidatedQuery(sql=sql, tables=(), row_limit=row_limit, limit_adjusted=False)


@pytest.fixture(scope="module")
def query_engine(readonly_role):
    assert readonly_role.url.database.endswith("_test")
    engine = create_query_engine(readonly_role.url)
    yield engine
    engine.dispose()


@pytest.fixture
def executor(readonly_grants, query_engine):
    return QueryExecutor(query_engine)


@pytest.fixture
def seeded(readonly_grants):
    seed_database(readonly_grants)
    return readonly_grants


@pytest.fixture
def statements(query_engine):
    """Every statement the executor sends, in order."""
    sent = []

    def record(conn, cursor, statement, parameters, context, executemany):
        sent.append(statement)

    event.listen(query_engine, "before_cursor_execute", record)
    yield sent
    event.remove(query_engine, "before_cursor_execute", record)


def failure(executor, query) -> QueryExecutionError:
    with pytest.raises(QueryExecutionError) as info:
        executor.execute(query)
    return info.value


def admin_scalar(test_engine, sql):
    with test_engine.connect() as conn:
        return conn.scalar(text(sql))


# ------------------------------------------------------------ happy path


def test_validated_query_runs_and_returns_structured_rows(seeded, executor):
    validated = SqlValidator(max_rows=5).validate(
        "SELECT id, email FROM customers WHERE email LIKE '%@%' ORDER BY id"
    )

    result = executor.execute(validated)

    assert isinstance(result, QueryResult)
    assert result.columns == ("id", "email")
    assert result.row_count == len(result.rows) == 5
    assert [row[0] for row in result.rows] == [1, 2, 3, 4, 5]
    assert all(isinstance(row, tuple) and "@" in row[1] for row in result.rows)


def test_transaction_starts_read_only_and_always_rolls_back(executor, statements):
    executor.execute(forged("SELECT 1 AS one"))

    assert statements[0] == "BEGIN"
    assert statements[1] == "SET TRANSACTION READ ONLY"
    assert statements[2:6] == [
        "SET LOCAL standard_conforming_strings = on",
        "SET LOCAL search_path = pg_catalog",
        "SET LOCAL statement_timeout = 5000",
        "SET LOCAL work_mem = 16384",
    ]
    assert statements[-2] == "SELECT 1 AS one"
    assert statements[-1] == "ROLLBACK"
    assert not any("COMMIT" in s.upper() for s in statements)


def test_failed_query_is_rolled_back_and_the_pool_stays_usable(executor, statements):
    failure(executor, forged("SELECT * FROM public.alembic_version"))
    assert statements[-1] == "ROLLBACK"

    assert executor.execute(forged("SELECT 2 AS two")).rows == ((2,),)


def test_session_settings_in_effect_during_the_query(executor):
    result = executor.execute(forged(
        "SELECT current_setting('transaction_read_only'), current_setting('standard_conforming_strings'),"
        " current_setting('search_path'), current_setting('statement_timeout'),"
        " current_setting('work_mem'), current_setting('temp_file_limit'), current_setting('is_superuser')"
    ))
    assert result.rows == (("on", "on", "pg_catalog", "5s", "16MB", "64MB", "off"),)


# ------------------------------------------------------------ fail-closed session checks


def test_unexpected_temp_file_limit_refuses_before_the_query_runs(readonly_grants, query_engine, statements, caplog):
    executor = QueryExecutor(query_engine, temp_file_limit_kb=1234)

    assert failure(executor, forged("SELECT 'never-run' AS x")).code == Code.UNSAFE_SESSION
    assert "SELECT 'never-run' AS x" not in statements
    assert statements[-1] == "ROLLBACK"
    assert "temp_file_limit" in caplog.text


def test_superuser_session_is_refused(readonly_grants, test_engine, monkeypatch, caplog):
    # Pretend no configured role is the test administrator so the URL checks
    # pass; the connection-time role check must still refuse a superuser.
    monkeypatch.setattr(config, "privileged_role_names", lambda: frozenset({"someone_else"}))
    engine = create_query_engine(test_engine.url)
    try:
        assert failure(QueryExecutor(engine), forged("SELECT 1")).code == Code.UNSAFE_SESSION
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()
    assert "QUERY_DB_USER role has prohibited role attributes: SUPERUSER" in caplog.text


def test_session_settings_check_still_refuses_a_superuser(readonly_grants, test_engine, monkeypatch, caplog):
    """Second, independent layer: the per-query settings check (is_superuser)."""
    monkeypatch.setattr(config, "privileged_role_names", lambda: frozenset({"someone_else"}))
    engine = create_query_engine(test_engine.url)
    event.remove(engine, "connect", qe._refuse_privileged_query_role)
    monkeypatch.setattr(event, "contains", lambda *args: True)  # let the constructor accept it
    try:
        assert failure(QueryExecutor(engine), forged("SELECT 1")).code == Code.UNSAFE_SESSION
    finally:
        engine.dispose()
    assert "is_superuser" in caplog.text


def test_administrator_engine_is_refused(test_engine):
    assert test_engine.url.username == config.role_name("admin")  # DB_USER, a superuser
    with pytest.raises(QueryExecutorConfigError):
        QueryExecutor(test_engine)


@pytest.mark.parametrize("role", ["app", "owner", "admin"])
def test_runtime_owner_and_admin_roles_are_refused(monkeypatch, no_connections, role):
    setting = config.ROLE_SETTINGS[role][0]
    monkeypatch.setenv(setting, "some_configured_role")
    url = "postgresql+psycopg://some_configured_role:pw@localhost:5433/querymind"
    with pytest.raises(QueryExecutorConfigError):
        create_query_engine(url)
    with pytest.raises(QueryExecutorConfigError):
        QueryExecutor(create_engine(url))


# ------------------------------------------------------------ database boundary


def test_read_only_transaction_blocks_writes_even_with_write_privileges(executor, readonly_role, test_engine):
    with test_engine.begin() as conn:
        assert_test_database(conn)
        conn.exec_driver_sql(f'GRANT USAGE, UPDATE ON SEQUENCE public.customers_id_seq TO "{readonly_role.name}"')
    # (readonly_grants reapplies the script for the next test, removing this grant.)

    assert failure(executor, forged("SELECT nextval('public.customers_id_seq')")).code == Code.READ_ONLY_VIOLATION
    assert failure(executor, forged("SELECT lo_create(0)")).code == Code.READ_ONLY_VIOLATION


@pytest.mark.parametrize("sql", [
    "SELECT * FROM public.alembic_version",
    "SELECT last_value FROM public.customers_id_seq",
    "SELECT * FROM pg_catalog.pg_authid",
    "SELECT pg_read_file('/etc/hostname')",
    "SELECT pg_ls_dir('.')",
])
def test_forbidden_tables_and_functions_are_denied(executor, sql):
    assert failure(executor, forged(sql)).code == Code.PERMISSION_DENIED


FORGED_WRITES = [
    "INSERT INTO public.customers (name, email) VALUES ('x', 'x@example.com')",
    "UPDATE public.customers SET name = 'x'",
    "DELETE FROM public.customers",
    "TRUNCATE public.customers",
    "DROP TABLE public.customers",
    "CREATE TABLE public.forged_table (id int)",
    "CREATE TEMP TABLE forged_table (id int)",
    "WITH gone AS (DELETE FROM public.customers RETURNING id) SELECT * FROM gone",
    "SELECT 1; DELETE FROM public.customers",
    "COPY public.customers TO STDOUT",
    "SET statement_timeout = 0",
    "GRANT SELECT ON public.alembic_version TO PUBLIC",
]


@pytest.mark.parametrize("sql", FORGED_WRITES)
def test_forged_write_and_ddl_statements_cannot_change_anything(seeded, executor, test_engine, sql):
    # Through the executor these fail at the earliest layer: DECLARE CURSOR
    # accepts only SELECT/VALUES, and multiple statements are refused.
    # The test below shows the role alone would stop them too.
    before = admin_scalar(test_engine, "SELECT count(*) FROM public.customers")
    assert before > 0

    failure(executor, forged(sql))

    assert admin_scalar(test_engine, "SELECT count(*) FROM public.customers") == before
    assert admin_scalar(test_engine, "SELECT to_regclass('public.forged_table')") is None
    assert admin_scalar(test_engine, "SELECT has_table_privilege('public', 'public.alembic_version', 'SELECT')") is False


@pytest.mark.parametrize(("sql", "sqlstate"), [
    ("INSERT INTO public.customers (name, email) VALUES ('x', 'x@example.com')", "42501"),
    ("UPDATE public.customers SET name = 'x'", "42501"),
    ("DELETE FROM public.customers", "42501"),
    ("TRUNCATE public.customers", "42501"),
    ("DROP TABLE public.customers", "42501"),
    ("ALTER TABLE public.customers ADD COLUMN forged int", "42501"),
    ("CREATE TABLE public.forged_table (id int)", "42501"),
    ("CREATE TEMP TABLE forged_table (id int)", "42501"),
    ("CREATE FUNCTION public.forged() RETURNS int LANGUAGE sql AS 'SELECT 1'", "42501"),
    ("GRANT pg_read_all_data TO CURRENT_USER", "42501"),
    ("SELECT * FROM public.alembic_version", "42501"),
    ("SELECT nextval('public.customers_id_seq')", "42501"),
    ("COPY public.customers TO '/tmp/forged.csv'", "42501"),
    ("SET temp_file_limit = -1", "42501"),
])
def test_role_privileges_alone_stop_writes_in_a_read_write_transaction(seeded, query_engine, test_engine, sql, sqlstate):
    """Without the executor, its cursor or a read-only transaction: the role's
    privileges by themselves refuse every write, DDL and forbidden read."""
    with query_engine.connect() as conn:
        conn = conn.execution_options(isolation_level="AUTOCOMMIT", no_parameters=True)
        assert_test_database(conn)
        conn.exec_driver_sql("BEGIN")
        try:
            conn.exec_driver_sql("SET TRANSACTION READ WRITE")  # override the role's default
            with pytest.raises(DBAPIError) as info:
                conn.exec_driver_sql(sql)
        finally:
            conn.exec_driver_sql("ROLLBACK")
    assert info.value.orig.sqlstate == sqlstate
    assert admin_scalar(test_engine, "SELECT count(*) FROM public.customers") == 100
    assert admin_scalar(test_engine, "SELECT to_regclass('public.forged_table')") is None


def test_role_cannot_pass_on_its_select_privilege(readonly_grants, query_engine):
    # A grantee without GRANT OPTION gets only a warning and grants nothing.
    with query_engine.connect() as conn:
        conn = conn.execution_options(isolation_level="AUTOCOMMIT", no_parameters=True)
        assert_test_database(conn)
        conn.exec_driver_sql("BEGIN")
        try:
            conn.exec_driver_sql("SET TRANSACTION READ WRITE")
            conn.exec_driver_sql("GRANT SELECT ON public.customers TO PUBLIC")
            assert conn.scalar(text(
                "SELECT has_table_privilege('public', 'public.customers', 'SELECT')"
            )) is False
        finally:
            conn.exec_driver_sql("ROLLBACK")


def test_role_default_transactions_are_read_only(readonly_grants, query_engine):
    with query_engine.connect() as conn:
        assert conn.scalar(text("SELECT current_setting('transaction_read_only')")) == "on"
        assert conn.scalar(text("SELECT current_setting('search_path')")) == "pg_catalog"


def test_search_path_prevents_look_alike_functions(executor, test_engine):
    with test_engine.begin() as conn:
        assert_test_database(conn)
        conn.exec_driver_sql(
            "CREATE FUNCTION public.upper(character varying) RETURNS text "
            "LANGUAGE sql IMMUTABLE AS $$ SELECT 'hijacked'::text $$"
        )
    try:
        # Control: with the default search_path, the exact-type look-alike wins.
        with test_engine.connect() as conn:
            assert conn.scalar(text("SELECT upper(CAST('abc' AS varchar))")) == "hijacked"

        result = executor.execute(forged("SELECT upper(CAST('abc' AS varchar)) AS u"))
        assert result.rows == (("ABC",),)
    finally:
        with test_engine.begin() as conn:
            assert_test_database(conn)
            conn.exec_driver_sql("DROP FUNCTION IF EXISTS public.upper(character varying)")


# ------------------------------------------------------------ resource limits


def test_statement_timeout_cancels_long_queries(readonly_grants, query_engine):
    executor = QueryExecutor(query_engine, statement_timeout_ms=200)

    started = time.monotonic()
    assert failure(executor, forged("SELECT pg_sleep(5)")).code == Code.TIMEOUT
    assert time.monotonic() - started < 3


def test_fetches_no_more_than_row_limit_even_if_sql_allows_more(executor):
    result = executor.execute(forged("SELECT n FROM generate_series(1, 10) AS n ORDER BY n LIMIT 10", row_limit=3))
    assert result.rows == ((1,), (2,), (3,))
    assert result.row_count == 3


def test_server_side_cursor_streams_instead_of_materialising(readonly_grants, query_engine):
    # Ten billion rows and no LIMIT: only a server-side cursor fetching
    # row_limit rows can answer this within a one-second timeout.
    executor = QueryExecutor(query_engine, statement_timeout_ms=1000)
    result = executor.execute(forged("SELECT generate_series(1, 10000000000) AS n", row_limit=3))
    assert result.rows == ((1,), (2,), (3,))


def test_string_literals_with_percent_and_colon_names_are_sent_verbatim(executor):
    result = executor.execute(forged(
        "SELECT '100%' AS pct, ':name' AS colon, '%(name)s' AS pyformat, '%s' AS fmt,"
        " 'a::b' AS casts, 'it''s' AS quote, E'\\\\' AS backslash"
    ))
    assert result.rows == (("100%", ":name", "%(name)s", "%s", "a::b", "it's", "\\"),)


def test_validated_like_patterns_with_percent_and_colon(seeded, executor):
    validated = SqlValidator(max_rows=500).validate(
        "SELECT count(*) AS n FROM customers WHERE email LIKE '%@%' AND name <> ':name'"
    )
    (count,), = executor.execute(validated).rows
    assert count == 100


# ------------------------------------------------------------ input checks (no connection)


@pytest.fixture
def no_connections(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("must be rejected before connecting")

    monkeypatch.setattr(Pool, "connect", refuse)


class SubclassedQuery(ValidatedQuery):
    pass


@pytest.mark.parametrize("query", [
    "SELECT 1",
    {"sql": "SELECT 1", "row_limit": 1},
    SubclassedQuery(sql="SELECT 1", tables=(), row_limit=1, limit_adjusted=False),
    None,
])
def test_only_validated_query_is_accepted(query_engine, no_connections, query):
    with pytest.raises(TypeError):
        QueryExecutor(query_engine).execute(query)


@pytest.mark.parametrize(("sql", "row_limit"), [
    ("", 1), ("   ", 1), (None, 1), ("SELECT 1", 0), ("SELECT 1", -1), ("SELECT 1", True),
    ("SELECT 1", 10_001), ("SELECT 1", 2.5), ("SELECT 1", "5"),
])
def test_malformed_validated_query_is_rejected(query_engine, no_connections, sql, row_limit):
    with pytest.raises(ValueError):
        QueryExecutor(query_engine).execute(
            ValidatedQuery(sql=sql, tables=(), row_limit=row_limit, limit_adjusted=False)
        )


@pytest.mark.parametrize("kwargs", [
    {"statement_timeout_ms": 0}, {"work_mem_kb": -1}, {"temp_file_limit_kb": True}, {"statement_timeout_ms": "5000"},
])
def test_bad_limits_are_rejected(query_engine, kwargs):
    with pytest.raises(QueryExecutorConfigError):
        QueryExecutor(query_engine, **kwargs)


def test_engine_is_required(no_connections):
    with pytest.raises(QueryExecutorConfigError):
        QueryExecutor(None)


# ------------------------------------------------------------ errors and logging


def test_errors_are_public_and_logs_hold_no_sql_or_credentials(executor, readonly_role, caplog):
    error = failure(executor, forged("SELECT 'secret-marker' FROM public.alembic_version"))

    assert error.code == Code.PERMISSION_DENIED
    assert "alembic_version" not in error.message and "secret-marker" not in error.message
    assert "secret-marker" not in caplog.text
    assert readonly_role.url.password not in caplog.text
    assert "sqlstate=42501" in caplog.text
    assert error.__cause__ is None and error.__suppress_context__


def test_connection_failure_is_database_unavailable_without_credentials(readonly_role, caplog):
    wrong = readonly_role.url.set(password="wrong-" + readonly_role.url.password[:6])
    engine = create_query_engine(wrong)
    try:
        error = failure(QueryExecutor(engine), forged("SELECT 1"))
    finally:
        engine.dispose()

    assert error.code == Code.DATABASE_UNAVAILABLE
    assert readonly_role.url.password not in caplog.text
    assert wrong.password not in caplog.text
    assert readonly_role.name not in caplog.text
    assert readonly_role.name not in error.message


# ------------------------------------------------------------ configuration


def test_query_engine_pool_is_small_and_separate(query_engine, readonly_role):
    assert query_engine.pool.size() == 2
    assert query_engine.pool._max_overflow == 0
    assert query_engine.url.username == readonly_role.name
    assert readonly_role.name not in config.privileged_role_names()


def test_create_query_engine_refuses_the_administrator_role(test_engine, no_connections):
    with pytest.raises(QueryExecutorConfigError):
        create_query_engine(test_engine.url)
    with pytest.raises(QueryExecutorConfigError):
        create_query_engine("sqlite:///x.db")


def test_unconfigured_executor_never_falls_back_to_database_url(monkeypatch, no_connections):
    monkeypatch.setattr(config, "QUERY_DATABASE_URL", None)
    qe._default_engine.cache_clear()
    try:
        with pytest.raises(QueryExecutorConfigError, match="QUERY_DB_USER"):
            get_query_executor()
    finally:
        qe._default_engine.cache_clear()


def test_query_database_url_building():
    common = dict(host="localhost", port="5433", database="querymind",
                  other_roles={"DB_USER": "querymind_user", "APP_DB_USER": "querymind_app",
                               "OWNER_DB_USER": "querymind_owner"})

    assert config.build_query_database_url(None, None, **common) is None
    url = config.build_query_database_url("querymind_readonly", "p@ss/w:rd%", **common)
    assert make_url(url.render_as_string(hide_password=False)).password == "p@ss/w:rd%"
    assert (url.username, url.host, url.port, url.database) == ("querymind_readonly", "localhost", 5433, "querymind")

    for user, password in [("querymind_readonly", None), (None, "secret")]:
        with pytest.raises(ValueError, match="set together"):
            config.build_query_database_url(user, password, **common)
    with pytest.raises(ValueError, match="not DB_USER"):
        config.build_query_database_url("querymind_user", "secret", **common)
    with pytest.raises(ValueError, match="not APP_DB_USER"):
        config.build_query_database_url("querymind_app", "secret", **common)
    with pytest.raises(ValueError, match="not OWNER_DB_USER"):
        config.build_query_database_url("querymind_owner", "secret", **common)


def test_resource_limit_defaults():
    assert config.QUERY_STATEMENT_TIMEOUT_MS == 5_000
    assert config.QUERY_WORK_MEM_KB == 16 * 1024
    assert config.QUERY_TEMP_FILE_LIMIT_KB == 64 * 1024


@pytest.mark.parametrize("raw", ["0", "-1", "1.5", "abc", "+5", "600001"])
def test_bad_statement_timeout_setting_fails_clearly(raw):
    with pytest.raises(ValueError, match="QUERY_STATEMENT_TIMEOUT_MS must be a whole number"):
        config.parse_int_setting(raw, name="QUERY_STATEMENT_TIMEOUT_MS", default=5000, minimum=1, maximum=600_000)


# ------------------------------------------------------------ connection lifecycle
# Regression tests for "rollback failed (ProgrammingError); discarding connection":
# Connection.execution_options() mutates the checkout in place, so yield_per set
# for the query also turned the closing ROLLBACK into
# "DECLARE ... CURSOR FOR ROLLBACK". Every connection was then discarded.


@pytest.fixture
def lifecycle(query_engine):
    """A freshly emptied pool plus counters of its connect/invalidate events."""
    query_engine.dispose()
    counts = {"connect": 0, "invalidate": 0}

    def on_connect(*args):
        counts["connect"] += 1

    def on_invalidate(*args):
        counts["invalidate"] += 1

    event.listen(query_engine, "connect", on_connect)
    event.listen(query_engine, "invalidate", on_invalidate)
    yield counts
    event.remove(query_engine, "connect", on_connect)
    event.remove(query_engine, "invalidate", on_invalidate)


def backend_pid(executor) -> int:
    return executor.execute(forged("SELECT pg_backend_pid() AS pid")).rows[0][0]


def server_state(test_engine, pid):
    """(state, open transaction?) of a backend, as the server sees it."""
    with test_engine.connect() as conn:
        return tuple(conn.execute(text(
            "SELECT state, xact_start IS NOT NULL FROM pg_stat_activity WHERE pid = :pid"
        ), {"pid": pid}).one())


def assert_no_discards(caplog, lifecycle):
    assert "rollback failed" not in caplog.text
    assert lifecycle["invalidate"] == 0


def test_rollback_really_succeeds_and_runs_on_a_plain_cursor(executor, query_engine, lifecycle, caplog):
    sent, completed = [], []

    def before(conn, cursor, statement, parameters, context, executemany):
        sent.append((statement, isinstance(cursor, psycopg.ServerCursor)))

    def after(conn, cursor, statement, parameters, context, executemany):
        completed.append(statement)  # only fires when the statement succeeded

    event.listen(query_engine, "before_cursor_execute", before)
    event.listen(query_engine, "after_cursor_execute", after)
    try:
        executor.execute(forged("SELECT 1 AS one"))
    finally:
        event.remove(query_engine, "before_cursor_execute", before)
        event.remove(query_engine, "after_cursor_execute", after)

    server_side = [statement for statement, is_server in sent if is_server]
    assert server_side == ["SELECT 1 AS one"]  # streaming for the query only
    assert sent[-1] == ("ROLLBACK", False)
    assert completed[-1] == "ROLLBACK"
    assert_no_discards(caplog, lifecycle)


def test_healthy_connection_is_reused_and_left_idle(executor, test_engine, lifecycle, caplog):
    pids = [backend_pid(executor) for _ in range(5)]

    assert len(set(pids)) == 1  # one connection, reused
    assert lifecycle["connect"] == 1
    assert server_state(test_engine, pids[0]) == ("idle", False)  # no open transaction
    assert_no_discards(caplog, lifecycle)


def test_streamed_query_closes_cursor_and_connection_is_reused(readonly_grants, query_engine, test_engine,
                                                               lifecycle, caplog):
    executor = QueryExecutor(query_engine, statement_timeout_ms=2000)
    first = backend_pid(executor)

    result = executor.execute(forged("SELECT generate_series(1, 10000000000) AS n", row_limit=3))

    assert result.rows == ((1,), (2,), (3,))
    assert backend_pid(executor) == first
    assert server_state(test_engine, first) == ("idle", False)
    assert_no_discards(caplog, lifecycle)


@pytest.mark.parametrize(("sql", "code", "timeout_ms"), [
    # Fails while the query is being declared/executed.
    ("SELECT * FROM public.alembic_version", Code.PERMISSION_DENIED, None),
    # Fails during FETCH: the third row divides by zero.
    ("SELECT 10 / (3 - n) AS x FROM generate_series(1, 5) AS n", Code.EXECUTION_FAILED, None),
    # Times out during FETCH, row by row.
    ("SELECT pg_sleep(0.3) AS s FROM generate_series(1, 5) AS n", Code.TIMEOUT, 200),
])
def test_failed_query_rolls_back_and_connection_is_reused(readonly_grants, query_engine, test_engine,
                                                          lifecycle, caplog, sql, code, timeout_ms):
    executor = QueryExecutor(query_engine, statement_timeout_ms=timeout_ms or 5000)
    first = backend_pid(executor)

    assert failure(executor, forged(sql)).code == code

    assert server_state(test_engine, first) == ("idle", False)  # not "idle in transaction (aborted)"
    assert backend_pid(executor) == first
    assert_no_discards(caplog, lifecycle)


def test_per_transaction_settings_do_not_leak_into_the_reused_connection(readonly_grants, query_engine, lifecycle):
    pid = backend_pid(QueryExecutor(query_engine, statement_timeout_ms=200, work_mem_kb=128))

    with query_engine.connect() as conn:  # the same pooled connection, outside the executor
        row = conn.execute(text(
            "SELECT pg_backend_pid(), current_setting('statement_timeout'), current_setting('work_mem'),"
            " current_setting('search_path'), current_setting('transaction_read_only')"
        )).one()
        conn.rollback()
    assert tuple(row) == (pid, "5s", "16MB", "pg_catalog", "on")  # role defaults, not 200ms / 128kB


def test_connection_killed_mid_query_is_discarded_and_replaced(readonly_grants, readonly_role, query_engine,
                                                               test_engine, lifecycle):
    executor = QueryExecutor(query_engine)
    outcome = {}

    def run():
        try:
            executor.execute(forged("SELECT pg_sleep(3) AS s"))
            outcome["result"] = "completed"
        except QueryExecutionError as exc:
            outcome["result"] = exc.code

    worker = threading.Thread(target=run)
    worker.start()
    pid = None
    deadline = time.monotonic() + 5
    while pid is None and time.monotonic() < deadline:
        with test_engine.connect() as conn:
            pid = conn.scalar(text(
                # The sleep runs during FETCH (the DECLARE itself returns at once).
                "SELECT pid FROM pg_stat_activity WHERE usename = :r AND state = 'active'"), {"r": readonly_role.name})
        time.sleep(0.05)
    assert pid is not None
    with test_engine.connect() as conn:
        assert_test_database(conn)
        assert conn.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
    worker.join(timeout=10)

    assert outcome["result"] == Code.DATABASE_UNAVAILABLE
    assert lifecycle["invalidate"] >= 1  # the broken connection was discarded
    assert backend_pid(executor) != pid  # a new, working connection replaces it


def test_connection_killed_while_idle_in_pool_is_replaced(executor, test_engine, lifecycle):
    pid = backend_pid(executor)
    with test_engine.connect() as conn:
        assert_test_database(conn)
        assert conn.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and server_state_exists(test_engine, pid):
        time.sleep(0.05)

    assert backend_pid(executor) != pid  # pre-ping noticed and reconnected
    assert lifecycle["connect"] == 2


def server_state_exists(test_engine, pid) -> bool:
    with test_engine.connect() as conn:
        return bool(conn.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}))


class FakeConnection:
    """Just enough of a Connection for _rollback()."""

    def __init__(self, *, status=TransactionStatus.IDLE, rollback_error=None):
        self.status, self.rollback_error = status, rollback_error
        self.invalidated = False
        self.statements = []

    def exec_driver_sql(self, statement):
        self.statements.append(statement)
        if self.rollback_error:
            raise self.rollback_error

    @property
    def connection(self):
        return SimpleNamespace(driver_connection=SimpleNamespace(info=SimpleNamespace(transaction_status=self.status)))

    def invalidate(self):
        self.invalidated = True


@pytest.mark.parametrize(("conn", "discarded"), [
    (FakeConnection(), False),
    (FakeConnection(rollback_error=RuntimeError("boom")), True),
    (FakeConnection(status=TransactionStatus.INTRANS), True),
    (FakeConnection(status=TransactionStatus.INERROR), True),
    (FakeConnection(status=TransactionStatus.UNKNOWN), True),
    (FakeConnection(status=TransactionStatus.ACTIVE), True),
])
def test_rollback_keeps_only_connections_proven_idle(conn, discarded, caplog):
    qe._rollback(conn)

    assert conn.statements == ["ROLLBACK"]
    assert conn.invalidated is discarded
    assert ("rollback failed" in caplog.text) is discarded


def test_engines_release_cursors_of_dead_connections(query_engine):
    assert event.contains(query_engine, "handle_error", qe._close_cursor_on_disconnect)


def test_executor_accepts_only_engines_with_the_role_check(test_engine, monkeypatch, no_connections):
    monkeypatch.setattr(config, "privileged_role_names", lambda: frozenset({"someone_else"}))
    with pytest.raises(QueryExecutorConfigError, match="create_query_engine"):
        QueryExecutor(test_engine)  # a plain engine, however its user is named
    with pytest.raises(QueryExecutorConfigError, match="create_query_engine"):
        QueryExecutor(create_engine(test_engine.url.set(username="querymind_readonly")))


@pytest.mark.parametrize(("is_disconnect", "closed"), [(True, True), (False, False)])
def test_cursor_cleanup_only_on_disconnect(is_disconnect, closed):
    cursor = SimpleNamespace(closed=False)
    cursor.close = lambda: setattr(cursor, "closed", True)
    qe._close_cursor_on_disconnect(SimpleNamespace(is_disconnect=is_disconnect,
                                                   execution_context=SimpleNamespace(cursor=cursor)))
    assert cursor.closed is closed


def test_cursor_cleanup_never_raises():
    def boom():
        raise RuntimeError("socket gone")

    qe._close_cursor_on_disconnect(SimpleNamespace(
        is_disconnect=True, execution_context=SimpleNamespace(cursor=SimpleNamespace(close=boom))))
    qe._close_cursor_on_disconnect(SimpleNamespace(is_disconnect=True, execution_context=None))


# ------------------------------------------------------------ connection-time role check (querymind_readonly)

GUARD_PREDEFINED = ["pg_read_all_data", "pg_write_all_data", "pg_monitor", "pg_signal_backend",
                    "pg_read_server_files", "pg_write_server_files", "pg_execute_server_program"]


def admin(test_engine, *statements):
    with test_engine.connect() as conn:
        conn = conn.execution_options(isolation_level="AUTOCOMMIT")
        assert_test_database(conn)
        for statement in statements:
            conn.exec_driver_sql(statement)


def connect_as(url) -> str:
    """Open one new connection through the real query engine."""
    engine = create_query_engine(url)
    try:
        with engine.connect() as conn:
            return conn.exec_driver_sql("SELECT current_user").scalar()
    finally:
        assert engine.pool.checkedout() == 0
        engine.dispose()


@contextlib.contextmanager
def temporarily(test_engine, apply, undo):
    admin(test_engine, *apply)
    try:
        yield
    finally:
        admin(test_engine, *undo)


def test_role_check_accepts_the_read_only_role_and_queries_run(readonly_grants, readonly_role, query_engine):
    assert event.contains(query_engine, "connect", qe._refuse_privileged_query_role)
    assert connect_as(readonly_role.url) == readonly_role.name
    result = QueryExecutor(query_engine).execute(forged("SELECT 1 AS one"))
    assert result.rows == ((1,),)


@pytest.mark.parametrize("predefined", GUARD_PREDEFINED)
def test_role_check_refuses_predefined_role_membership(readonly_grants, readonly_role, test_engine, predefined, caplog):
    name = readonly_role.name
    with temporarily(test_engine, [f'GRANT {predefined} TO "{name}"'], [f'REVOKE {predefined} FROM "{name}"']):
        with pytest.raises(UnsafeQueryRoleError, match=f"predefined roles {predefined}"):
            connect_as(readonly_role.url)
    assert f"QUERY_DB_USER role is a member of predefined roles {predefined}" in caplog.text
    assert readonly_role.url.password not in caplog.text
    assert connect_as(readonly_role.url) == name  # accepted again once revoked


def test_role_check_refuses_custom_indirect_and_noinherit_membership(readonly_grants, readonly_role, test_engine):
    name, middle = readonly_role.name, f"qm_middle_ro_{secrets.token_hex(3)}"
    admin(test_engine, f'CREATE ROLE "{middle}" NOLOGIN')
    try:
        with temporarily(test_engine, [f'GRANT "{middle}" TO "{name}"'], [f'REVOKE "{middle}" FROM "{name}"']):
            with pytest.raises(UnsafeQueryRoleError, match="member of 1 other role"):
                connect_as(readonly_role.url)
            with temporarily(test_engine, [f'GRANT pg_read_all_data TO "{middle}"'],
                             [f'REVOKE pg_read_all_data FROM "{middle}"']):
                with pytest.raises(UnsafeQueryRoleError, match="pg_read_all_data and 1 other role"):
                    connect_as(readonly_role.url)  # indirect: through the custom role
        with temporarily(test_engine, [f'GRANT pg_write_all_data TO "{name}" WITH INHERIT FALSE, SET TRUE'],
                         [f'REVOKE pg_write_all_data FROM "{name}"']):
            with pytest.raises(UnsafeQueryRoleError, match="pg_write_all_data"):
                connect_as(readonly_role.url)  # NOINHERIT: SET ROLE would still work
    finally:
        admin(test_engine, f'DROP ROLE IF EXISTS "{middle}"')
    assert connect_as(readonly_role.url) == name


@pytest.mark.parametrize("attribute", ["SUPERUSER", "CREATEDB", "CREATEROLE", "REPLICATION", "BYPASSRLS"])
def test_role_check_refuses_unsafe_attributes(readonly_grants, readonly_role, test_engine, attribute):
    name = readonly_role.name
    with temporarily(test_engine, [f'ALTER ROLE "{name}" {attribute}'], [f'ALTER ROLE "{name}" NO{attribute}']):
        with pytest.raises(UnsafeQueryRoleError, match=f"prohibited role attributes: {attribute}"):
            connect_as(readonly_role.url)
    assert connect_as(readonly_role.url) == name


@pytest.mark.parametrize("what", ["database", "schema", "table", "function"])
def test_role_check_refuses_ownership(readonly_grants, readonly_role, test_engine, what):
    name = readonly_role.name
    with test_engine.connect() as conn:
        db, db_owner, schema_owner = conn.exec_driver_sql(
            "SELECT current_database(), pg_get_userbyid(d.datdba), pg_get_userbyid(n.nspowner) "
            "FROM pg_database d, pg_namespace n WHERE d.datname = current_database() AND n.nspname = 'public'").one()
    suffix = secrets.token_hex(3)
    apply, undo, expected = {
        "database": ([f'ALTER DATABASE "{db}" OWNER TO "{name}"'], [f'ALTER DATABASE "{db}" OWNER TO "{db_owner}"'],
                     "owns the database"),  # the database ACL is restored by the script below
        "schema": ([f'ALTER SCHEMA public OWNER TO "{name}"'], [f'ALTER SCHEMA public OWNER TO "{schema_owner}"'],
                   "owns QueryMind's schemas"),
        "table": ([f"CREATE TABLE public.qm_owned_{suffix} (id int)", f'ALTER TABLE public.qm_owned_{suffix} OWNER TO "{name}"'],
                  [f"DROP TABLE public.qm_owned_{suffix}"], "owns QueryMind's schemas, tables"),
        "function": ([f"CREATE FUNCTION public.qm_owned_{suffix}() RETURNS int LANGUAGE sql AS 'SELECT 1'",
                      f'ALTER FUNCTION public.qm_owned_{suffix}() OWNER TO "{name}"'],
                     [f"DROP FUNCTION public.qm_owned_{suffix}()"], "tables or functions"),
    }[what]
    try:
        with temporarily(test_engine, apply, undo):
            with pytest.raises(UnsafeQueryRoleError, match=expected):
                connect_as(readonly_role.url)
    finally:
        apply_readonly_role_script(test_engine, name)  # restores grants an owner change rewrote
    assert connect_as(readonly_role.url) == name


def test_role_check_refuses_an_identity_mismatch(readonly_grants, readonly_role, test_engine, monkeypatch):
    """Signed in as one role, running as another (here the administrator with
    role=<read-only role>): every attribute of current_user looks safe, only
    the session_user/current_user comparison catches it."""
    monkeypatch.setattr(config, "privileged_role_names", lambda: frozenset({"someone_else"}))
    switched = test_engine.url.update_query_dict({"options": f"-c role={readonly_role.name}"})
    with pytest.raises(UnsafeQueryRoleError, match="runs as a different role"):
        connect_as(switched)


def test_role_check_runs_on_every_new_pooled_connection(readonly_grants, readonly_role, test_engine):
    name = readonly_role.name
    engine = create_query_engine(readonly_role.url)
    try:
        first = engine.connect()  # new connection: checked and accepted
        with temporarily(test_engine, [f'GRANT pg_read_all_data TO "{name}"'],
                         [f'REVOKE pg_read_all_data FROM "{name}"']):
            with pytest.raises(UnsafeQueryRoleError):
                engine.connect()  # the pool must open a second connection: checked and refused
        first.close()
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


def test_executor_reports_a_refused_connection_as_unsafe_session(readonly_grants, readonly_role, test_engine):
    name = readonly_role.name
    engine = create_query_engine(readonly_role.url)
    try:
        with temporarily(test_engine, [f'GRANT pg_read_all_data TO "{name}"'],
                         [f'REVOKE pg_read_all_data FROM "{name}"']):
            error = failure(QueryExecutor(engine), forged("SELECT 'never-run-marker' AS x"))
        assert error.code == Code.UNSAFE_SESSION and "pg_read_all_data" not in error.message
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


# ------------------------------------------------------------ per-query role check (pooled connections)


def test_query_engine_recycles_pooled_connections_every_30_minutes(query_engine):
    assert qe.POOL_RECYCLE_SECONDS == 1800
    assert query_engine.pool._recycle == 1800


@contextlib.contextmanager
def recording_engine(url):
    """A real query engine plus everything it sends and how many connections it opened."""
    engine = create_query_engine(url)
    sent, opened = [], []
    event.listen(engine, "before_cursor_execute", lambda c, cur, statement, *a: sent.append(statement))
    event.listen(engine, "connect", lambda *a: opened.append(1), insert=True)  # before the role check
    try:
        yield engine, sent, opened
    finally:
        engine.dispose()


@pytest.mark.parametrize(("apply", "undo", "logged"), [
    ('GRANT pg_read_all_data TO "{r}"', 'REVOKE pg_read_all_data FROM "{r}"', "predefined roles pg_read_all_data"),
    ('GRANT pg_write_all_data TO "{r}" WITH INHERIT FALSE, SET TRUE', 'REVOKE pg_write_all_data FROM "{r}"',
     "pg_write_all_data"),
    ('ALTER ROLE "{r}" CREATEDB', 'ALTER ROLE "{r}" NOCREATEDB', "prohibited role attributes: CREATEDB"),
    ('ALTER ROLE "{r}" BYPASSRLS', 'ALTER ROLE "{r}" NOBYPASSRLS', "prohibited role attributes: BYPASSRLS"),
])
def test_change_after_pooling_is_refused_before_the_query_runs(readonly_grants, readonly_role, test_engine,
                                                              caplog, apply, undo, logged):
    name = readonly_role.name
    with recording_engine(readonly_role.url) as (engine, sent, opened):
        executor = QueryExecutor(engine)
        assert executor.execute(forged("SELECT 1 AS one")).rows == ((1,),)
        assert (len(opened), engine.pool.checkedin()) == (1, 1)  # one checked connection, now pooled

        with temporarily(test_engine, [apply.format(r=name)], [undo.format(r=name)]):
            sent.clear()
            error = failure(executor, forged("SELECT 'never-run-marker' AS x"))
            assert error.code == Code.UNSAFE_SESSION
            assert len(opened) == 1  # the pooled connection was reused: the per-query check caught it
            assert not any("never-run-marker" in statement for statement in sent)
            assert sent[-1] == "ROLLBACK"
            # Discarded, never reused: the pooled record no longer holds a connection.
            assert [record.dbapi_connection for record in engine.pool._pool.queue] == [None]
            assert "Query execution refused: the QUERY_DB_USER role" in caplog.text and logged in caplog.text
            assert logged not in error.message

            # A replacement connection is refused by the connection-time check.
            assert failure(executor, forged("SELECT 1 AS one")).code == Code.UNSAFE_SESSION
            assert len(opened) == 2

        # Once the change is undone, a new connection passes both checks.
        assert executor.execute(forged("SELECT 1 AS one")).rows == ((1,),)
        assert len(opened) == 3
