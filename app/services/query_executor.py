"""Run a validated query as the read-only query role, and nothing else.

The validator is not the security boundary; the database is. This module only
ever runs ValidatedQuery.sql, as a dedicated login role that may SELECT the six
application tables and nothing more (scripts/readonly_role.sql), on its own
engine and credentials (QUERY_DATABASE_URL). It never falls back to the
runtime, owner or administrator connections.

Every execution is one explicit transaction on a connection in driver
autocommit mode, so the statements below are exactly what the server sees:

    BEGIN
    SET TRANSACTION READ ONLY                    -- first statement of the transaction
    SET LOCAL standard_conforming_strings = on
    SET LOCAL search_path = pg_catalog           -- no look-alike functions/operators
    SET LOCAL statement_timeout = <ms>
    SET LOCAL work_mem = <kB>
    SELECT <the settings that are now in effect> -- verified; mismatch = refuse
    SELECT <role facts: app/database/role_guard.py> -- attributes, memberships,
                                                 -- ownership, role switch; any = refuse
    DECLARE <server-side cursor> FOR <ValidatedQuery.sql>
    FETCH <row_limit>                            -- never more than row_limit rows
    ROLLBACK                                     -- always; nothing is ever committed

temp_file_limit is superuser-only, so the role carries it (set by an
administrator) and the executor verifies it before running anything.

The query is sent as-is with no parameter set (exec_driver_sql with the
no_parameters option), so neither SQLAlchemy (":name") nor psycopg ("%s")
reinterprets anything inside its string literals.

Approval is not handled here: callers must only pass queries a user has
explicitly approved. This module knows nothing about Gemini or HTTP.
"""

from __future__ import annotations

import functools
import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from psycopg.pq import TransactionStatus
from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL, Connection, Engine, make_url
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.core import config
from app.database import role_guard
from app.services.sql_validator import ValidatedQuery

logger = logging.getLogger(__name__)

POOL_SIZE = 2
MAX_OVERFLOW = 0
CONNECT_TIMEOUT_SECONDS = 5
POOL_TIMEOUT_SECONDS = 10
# Pooled connections are replaced after 30 minutes, so the connection-time role
# check runs again at least that often (the per-query check runs every time).
POOL_RECYCLE_SECONDS = 1800

# Settings read back after they are applied. pg_settings reports integer
# settings in their base unit (ms, kB), so the comparison is exact.
_VERIFY_SQL = """\
SELECT
  pg_catalog.current_setting('transaction_read_only') AS transaction_read_only,
  pg_catalog.current_setting('standard_conforming_strings') AS standard_conforming_strings,
  pg_catalog.current_setting('search_path') AS search_path,
  pg_catalog.current_setting('is_superuser') AS is_superuser,
  (SELECT setting FROM pg_catalog.pg_settings WHERE name = 'statement_timeout') AS statement_timeout,
  (SELECT setting FROM pg_catalog.pg_settings WHERE name = 'work_mem') AS work_mem,
  (SELECT setting FROM pg_catalog.pg_settings WHERE name = 'temp_file_limit') AS temp_file_limit,
  CAST(current_user AS pg_catalog.text) AS current_user"""


class QueryExecutorConfigError(RuntimeError):
    """The executor is not configured safely. Raised before any connection."""


class UnsafeQueryRoleError(QueryExecutorConfigError):
    """A new query-role connection is privileged; it was closed unused."""


class _RoleNoLongerSafe(Exception):
    """The per-query role check failed on a pooled connection."""


def _refuse_privileged_query_role(dbapi_connection, connection_record) -> None:
    """Runs on every new connection of the query engine, before any query:
    the role actually connected (not the configured name) must have no
    elevated attributes, no role memberships (pg_* predefined roles, custom,
    indirect or NOINHERIT), own neither the database nor any QueryMind
    schema, relation or function, and must be the role it signed in as.
    See app/database/role_guard.py."""
    try:
        facts = role_guard.inspect_connected_role(dbapi_connection)
    except role_guard.RoleCheckUnavailable as exc:
        raise UnsafeQueryRoleError(str(exc)) from None
    reason = role_guard.refusal_reason(facts, may_own_objects=False)
    if reason:
        role_guard.refuse(dbapi_connection, "QUERY_DB_USER", reason, UnsafeQueryRoleError,
                          "Use the read-only role created by scripts/readonly_role.sql.")


class QueryExecutionErrorCode(StrEnum):
    UNSAFE_SESSION = "unsafe_session"
    TIMEOUT = "timeout"
    PERMISSION_DENIED = "permission_denied"
    READ_ONLY_VIOLATION = "read_only_violation"
    RESOURCE_LIMIT = "resource_limit"
    DATABASE_UNAVAILABLE = "database_unavailable"
    EXECUTION_FAILED = "execution_failed"


_PUBLIC_MESSAGES = {
    QueryExecutionErrorCode.UNSAFE_SESSION: "The query was not run: the database session could not be verified as safe.",
    QueryExecutionErrorCode.TIMEOUT: "The query took too long and was cancelled.",
    QueryExecutionErrorCode.PERMISSION_DENIED: "The query tried to read data it is not allowed to access.",
    QueryExecutionErrorCode.READ_ONLY_VIOLATION: "The query tried to change data; only reading is allowed.",
    QueryExecutionErrorCode.RESOURCE_LIMIT: "The query needed more resources than allowed.",
    QueryExecutionErrorCode.DATABASE_UNAVAILABLE: "The database is not available right now.",
    QueryExecutionErrorCode.EXECUTION_FAILED: "The query could not be run.",
}


class QueryExecutionError(Exception):
    """The query was not run, or failed. `code` is stable; `message` is fixed
    text that never contains SQL, data, settings or connection details."""

    def __init__(self, code: QueryExecutionErrorCode) -> None:
        self.code = code
        self.message = _PUBLIC_MESSAGES[code]
        super().__init__(self.message)


@dataclass(frozen=True)
class QueryResult:
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    row_count: int


def _is_privileged(username: str | None) -> bool:
    """The runtime, owner and administrator roles may never run generated SQL."""
    return not username or username in config.privileged_role_names()


def create_query_engine(url: str | URL) -> Engine:
    """A small, separate pool for the query role. Refuses the application role."""
    url = make_url(url)
    if url.get_backend_name() != "postgresql":
        raise QueryExecutorConfigError("The query database must be PostgreSQL.")
    if _is_privileged(url.username):
        raise QueryExecutorConfigError("The query database URL must use the separate read-only role.")
    engine = create_engine(
        url,
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        pool_timeout=POOL_TIMEOUT_SECONDS,
        pool_recycle=POOL_RECYCLE_SECONDS,
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
            "application_name": "querymind-query-executor",
        },
    )
    event.listen(engine, "connect", _refuse_privileged_query_role)
    _install_cursor_cleanup(engine)
    return engine


def _close_cursor_on_disconnect(context) -> None:
    """On a disconnect SQLAlchemy discards the connection but deliberately
    leaves the DBAPI cursor alone. Close it here so a server-side cursor on a
    dead connection is released too. psycopg only marks it closed in that
    case (it sends nothing to a connection that is not usable)."""
    # The cursor lives on the execution context (ExceptionContext.cursor is
    # declared but not populated by SQLAlchemy 2.1).
    cursor = getattr(context.execution_context, "cursor", None)
    if context.is_disconnect and cursor is not None:
        try:
            cursor.close()
        except Exception:  # noqa: BLE001 - cleanup must never replace the real error
            pass


def _install_cursor_cleanup(engine: Engine) -> None:
    if not event.contains(engine, "handle_error", _close_cursor_on_disconnect):
        event.listen(engine, "handle_error", _close_cursor_on_disconnect)


class QueryExecutor:
    def __init__(
        self,
        engine: Engine,
        *,
        statement_timeout_ms: int | None = None,
        work_mem_kb: int | None = None,
        temp_file_limit_kb: int | None = None,
    ) -> None:
        if not isinstance(engine, Engine):
            raise QueryExecutorConfigError("QueryExecutor needs the query role's engine.")
        if _is_privileged(engine.url.username):
            raise QueryExecutorConfigError("The query engine must use the separate read-only role.")
        if not event.contains(engine, "connect", _refuse_privileged_query_role):
            # Only create_query_engine() engines carry the connection-time role check.
            raise QueryExecutorConfigError("The query engine must be created with create_query_engine().")
        _install_cursor_cleanup(engine)
        self._engine = engine
        self._expected_user = engine.url.username
        self._statement_timeout_ms = _positive_int(
            config.QUERY_STATEMENT_TIMEOUT_MS if statement_timeout_ms is None else statement_timeout_ms,
            "statement_timeout_ms",
        )
        self._work_mem_kb = _positive_int(
            config.QUERY_WORK_MEM_KB if work_mem_kb is None else work_mem_kb, "work_mem_kb"
        )
        self._temp_file_limit_kb = _positive_int(
            config.QUERY_TEMP_FILE_LIMIT_KB if temp_file_limit_kb is None else temp_file_limit_kb,
            "temp_file_limit_kb",
        )

    def execute(self, query: ValidatedQuery) -> QueryResult:
        """Run an approved, validated query and return at most row_limit rows.

        Raises TypeError/ValueError for an argument that is not a well-formed
        ValidatedQuery (before connecting), and QueryExecutionError otherwise.
        """
        sql, row_limit = _checked(query)
        try:
            with self._engine.connect() as conn:
                # Connection.execution_options() changes this checkout in place
                # (it returns the same object), so only options that must apply
                # to every statement of the checkout are set here. The pool
                # restores the isolation level when the connection is returned.
                # Driver autocommit: BEGIN below is the only transaction start
                # and nothing (such as a driver-issued BEGIN) precedes it; the
                # SQLAlchemy-level "transaction" is then only bookkeeping.
                # no_parameters: the driver gets cursor.execute(sql) with no
                # parameter set, so it never treats "%" in the SQL as a placeholder.
                conn = conn.execution_options(isolation_level="AUTOCOMMIT", no_parameters=True)
                discard = False
                try:
                    return self._run(conn, sql, row_limit)
                except _RoleNoLongerSafe:
                    discard = True
                    raise QueryExecutionError(QueryExecutionErrorCode.UNSAFE_SESSION) from None
                finally:
                    _rollback(conn)
                    if discard:
                        # Never reuse it: a replacement goes through the
                        # connection-time role check again.
                        conn.invalidate()
        except QueryExecutionError:
            raise
        except UnsafeQueryRoleError:
            # Already logged (reason only); the connection was closed unused.
            raise QueryExecutionError(QueryExecutionErrorCode.UNSAFE_SESSION) from None
        except PoolTimeoutError:
            logger.warning("Query execution: no connection available from the query pool")
            raise QueryExecutionError(QueryExecutionErrorCode.DATABASE_UNAVAILABLE) from None
        except DBAPIError as exc:
            raise _public_error(exc) from None
        except SQLAlchemyError as exc:
            logger.error("Query execution failed: %s", type(exc).__name__)
            raise QueryExecutionError(QueryExecutionErrorCode.EXECUTION_FAILED) from None

    def _run(self, conn: Connection, sql: str, row_limit: int) -> QueryResult:
        conn.exec_driver_sql("BEGIN")
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        conn.exec_driver_sql("SET LOCAL standard_conforming_strings = on")
        conn.exec_driver_sql("SET LOCAL search_path = pg_catalog")
        # Integers checked in __init__; without a unit they mean ms and kB.
        conn.exec_driver_sql(f"SET LOCAL statement_timeout = {self._statement_timeout_ms:d}")
        conn.exec_driver_sql(f"SET LOCAL work_mem = {self._work_mem_kb:d}")
        self._verify(conn.exec_driver_sql(_VERIFY_SQL).mappings().one())
        self._verify_role(conn)

        # yield_per makes SQLAlchemy use a server-side cursor and fetch in
        # batches of row_limit, so one FETCH of row_limit rows is all that runs.
        # Passed for this statement only: set on the connection, it would also
        # wrap the closing ROLLBACK in "DECLARE ... CURSOR FOR ROLLBACK".
        result = conn.exec_driver_sql(sql, execution_options={"yield_per": row_limit})
        try:
            columns = tuple(result.keys())
            rows = tuple(tuple(row) for row in result.fetchmany(row_limit))
        finally:
            result.close()
        return QueryResult(columns=columns, rows=rows, row_count=len(rows))

    def _verify_role(self, conn: Connection) -> None:
        """The connection-time role rules, again, on this (possibly pooled)
        connection: no prohibited attributes, memberships or ownership, and
        no role switch. Runs before the query's SQL is sent."""
        try:
            facts = role_guard.facts_from_row(conn.exec_driver_sql(role_guard.ROLE_CHECK_SQL).one_or_none())
        except role_guard.RoleCheckUnavailable:
            reason = "could not be verified"
        else:
            reason = role_guard.refusal_reason(facts, may_own_objects=False)
        if reason:
            logger.error("Query execution refused: the QUERY_DB_USER role %s", reason)
            raise _RoleNoLongerSafe

    def _verify(self, actual) -> None:
        expected = {
            "transaction_read_only": "on",
            "standard_conforming_strings": "on",
            "search_path": "pg_catalog",
            "is_superuser": "off",
            "statement_timeout": str(self._statement_timeout_ms),
            "work_mem": str(self._work_mem_kb),
            "temp_file_limit": str(self._temp_file_limit_kb),
            "current_user": self._expected_user,
        }
        mismatched = sorted(name for name, value in expected.items() if actual[name] != value)
        if mismatched:
            # Names only: setting values could reveal the role name.
            logger.error("Query execution refused: unexpected session settings: %s", ", ".join(mismatched))
            raise QueryExecutionError(QueryExecutionErrorCode.UNSAFE_SESSION)


@functools.cache
def _default_engine() -> Engine:
    if config.QUERY_DATABASE_URL is None:
        raise QueryExecutorConfigError(
            "Query execution is not configured: set QUERY_DB_USER and QUERY_DB_PASSWORD."
        )
    return create_query_engine(config.QUERY_DATABASE_URL)


def get_query_executor() -> QueryExecutor:
    return QueryExecutor(_default_engine())


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _positive_int(value: object, name: str) -> int:
    if type(value) is not int or value < 1:
        raise QueryExecutorConfigError(f"{name} must be a positive whole number.")
    return value


def _checked(query: object) -> tuple[str, int]:
    # Exact type: the only producer is SqlValidator. (Construction cannot be
    # prevented, which is why the database role is the real boundary.)
    if type(query) is not ValidatedQuery:
        raise TypeError("QueryExecutor.execute() accepts only a ValidatedQuery.")
    if not isinstance(query.sql, str) or not query.sql.strip():
        raise ValueError("ValidatedQuery.sql must be non-empty text.")
    limit = query.row_limit
    if type(limit) is not int or not 1 <= limit <= config.MAX_RESULT_ROWS_CEILING:
        raise ValueError(f"ValidatedQuery.row_limit must be from 1 to {config.MAX_RESULT_ROWS_CEILING}.")
    return query.sql, limit


def _rollback(conn: Connection) -> None:
    """End the transaction without committing, and prove it ended.

    After ROLLBACK the driver must report the connection idle (outside any
    transaction); only then is it returned to the pool for reuse. If ROLLBACK
    fails or the connection is in any other state (still in a transaction,
    broken, closed), it is discarded instead, so no transaction or session
    state can carry over to the next query.
    """
    try:
        conn.exec_driver_sql("ROLLBACK")
        status = conn.connection.driver_connection.info.transaction_status
        if status != TransactionStatus.IDLE:
            raise RuntimeError(f"connection is {status.name} after ROLLBACK")
    except Exception as exc:  # noqa: BLE001 - must never mask the original outcome
        logger.warning("Query execution: rollback failed (%s); discarding connection", type(exc).__name__)
        conn.invalidate()


# SQLSTATE -> public code. Classes are matched by their first two characters.
_SQLSTATE_CODES = {
    "57014": QueryExecutionErrorCode.TIMEOUT,  # query_canceled (statement_timeout)
    "55P03": QueryExecutionErrorCode.TIMEOUT,  # lock_not_available (lock_timeout)
    "25P04": QueryExecutionErrorCode.TIMEOUT,  # transaction_timeout
    "42501": QueryExecutionErrorCode.PERMISSION_DENIED,
    "25006": QueryExecutionErrorCode.READ_ONLY_VIOLATION,
}
_SQLSTATE_CLASSES = {
    "53": QueryExecutionErrorCode.RESOURCE_LIMIT,  # incl. 53400 temp_file_limit exceeded
    "54": QueryExecutionErrorCode.RESOURCE_LIMIT,  # program_limit_exceeded
    "08": QueryExecutionErrorCode.DATABASE_UNAVAILABLE,  # connection exceptions
    "28": QueryExecutionErrorCode.DATABASE_UNAVAILABLE,  # authentication failures
    "57": QueryExecutionErrorCode.DATABASE_UNAVAILABLE,  # e.g. admin shutdown
}
# Classes whose server messages may name the role, host or database: not logged.
_UNLOGGED_MESSAGE_CLASSES = {"08", "28"}


def _public_error(exc: DBAPIError) -> QueryExecutionError:
    """Map a driver error to a public code; log details without credentials.

    The SQLAlchemy exception text (which includes the statement) and the
    driver's full message (which may include connection details) are never
    logged. Only the error type, SQLSTATE and the server's primary message are.
    """
    orig = exc.orig
    sqlstate = getattr(orig, "sqlstate", None) or ""
    code = _SQLSTATE_CODES.get(sqlstate) or _SQLSTATE_CLASSES.get(sqlstate[:2])
    if code is None:
        code = (
            QueryExecutionErrorCode.DATABASE_UNAVAILABLE
            if exc.connection_invalidated or not sqlstate
            else QueryExecutionErrorCode.EXECUTION_FAILED
        )
    detail = ""
    if sqlstate and sqlstate[:2] not in _UNLOGGED_MESSAGE_CLASSES:
        diag = getattr(orig, "diag", None)
        detail = getattr(diag, "message_primary", None) or ""
    logger.warning(
        "Query execution failed: %s sqlstate=%s code=%s%s",
        type(orig).__name__, sqlstate or "-", code.value, f" detail={detail!r}" if detail else "",
    )
    return QueryExecutionError(code)
