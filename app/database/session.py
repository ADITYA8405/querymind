"""Database engines: the runtime connection and the owner connection.

Runtime (querymind_app, APP_DB_USER): the only connection the FastAPI app
uses. Created lazily on first use, so importing the app needs no database
settings; a missing setting fails with DatabaseConfigError naming it.
Every new connection is checked: a superuser, a role with elevated attributes,
a member of any other role (predefined pg_* roles such as pg_read_all_data,
pg_write_all_data or pg_monitor included, directly or through other roles), or
one that owns (or can act as the owner of) QueryMind's database, schemas or
tables is refused before it is used. So the owner or administrator can never
be used to serve requests, by mistake or as a fallback, and a membership
granted after the role was set up is caught at the next connection.

Owner (querymind_owner, OWNER_DB_USER): Alembic and administrative commands
only (migrations/env.py, app/database/seed.py, app/auth/manage.py). Never
pooled, never used by request handlers. Every owner connection is checked
too, on the role it actually connected as (not the configured name): a
superuser, CREATEDB, CREATEROLE, REPLICATION or BYPASSRLS role, a member of any
other role, the owner of the database itself, or a session whose current and
session users differ is refused. (The shared checks: app/database/role_guard.py.)

The read-only role for approved queries has its own engine
(app/services/query_executor.py).
"""

import functools
import logging

from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL, Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.core import config
from app.core.config import DatabaseConfigError
from app.database import role_guard

logger = logging.getLogger(__name__)

# Connection budget (per worker process). querymind_app has CONNECTION LIMIT 20
# (scripts/app_role.sql): workers x (pool size + overflow) must stay below it.
# Requests hold a connection only for one short approval transaction.
CONNECT_TIMEOUT_SECONDS = 5  # TCP connect + authentication
POOL_TIMEOUT_SECONDS = 10  # waiting for a free pooled connection
POOL_RECYCLE_SECONDS = 1800  # replace connections older than 30 minutes
APP_APPLICATION_NAME = "querymind-app"
OWNER_APPLICATION_NAME = "querymind-owner"


class UnsafeDatabaseRoleError(DatabaseConfigError):
    """The runtime connection's role is privileged; it was closed unused."""


class UnsafeOwnerRoleError(DatabaseConfigError):
    """The owner connection's role is privileged; it was closed unused."""


def _refuse_privileged_runtime_role(dbapi_connection, connection_record) -> None:
    """Runtime role: no attributes, memberships, ownership or role switch."""
    try:
        facts = role_guard.inspect_connected_role(dbapi_connection)
    except role_guard.RoleCheckUnavailable as exc:
        raise UnsafeDatabaseRoleError(str(exc)) from None
    reason = role_guard.refusal_reason(facts, may_own_objects=False)
    if reason:
        role_guard.refuse(dbapi_connection, "APP_DB_USER", reason, UnsafeDatabaseRoleError,
                          "Use the least-privilege querymind_app role (scripts/app_role.sql).")


def create_app_engine(url: str | URL) -> Engine:
    """The runtime engine: bounded pool, finite timeouts, no parameters in
    error messages, and a privilege check on every new connection."""
    engine = create_engine(
        url,
        pool_size=config.APP_DB_POOL_SIZE,
        max_overflow=config.APP_DB_MAX_OVERFLOW,
        pool_timeout=POOL_TIMEOUT_SECONDS,
        pool_recycle=POOL_RECYCLE_SECONDS,
        pool_pre_ping=True,
        hide_parameters=True,  # approval SQL and questions never appear in error text
        connect_args={
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
            "application_name": APP_APPLICATION_NAME,
        },
    )
    event.listen(engine, "connect", _refuse_privileged_runtime_role)
    return engine


@functools.cache
def get_engine() -> Engine:
    """The app's runtime engine (one per process)."""
    return create_app_engine(config.runtime_database_url())


@functools.cache
def _runtime_sessionmaker() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), autoflush=False)


def SessionLocal() -> Session:  # noqa: N802 - kept from the previous sessionmaker name
    """A new runtime session (querymind_app)."""
    return _runtime_sessionmaker()()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _refuse_privileged_owner_role(dbapi_connection, connection_record) -> None:
    """Owner role: owns QueryMind's schemas and tables, but no attributes,
    memberships, database ownership or role switch."""
    try:
        facts = role_guard.inspect_connected_role(dbapi_connection)
    except role_guard.RoleCheckUnavailable as exc:
        raise UnsafeOwnerRoleError(str(exc)) from None
    reason = role_guard.refusal_reason(facts, may_own_objects=True)
    if reason:
        role_guard.refuse(dbapi_connection, "OWNER_DB_USER", reason, UnsafeOwnerRoleError,
                          "Migrations and administrative commands must use the dedicated querymind_owner "
                          "role (scripts/owner_role.sql), never a superuser, administrator or database owner.")


def create_owner_engine() -> Engine:
    """The owner connection, for Alembic and administrative commands only.
    Unpooled: each command opens what it needs and closes it. Every connection
    is checked before use (see _OWNER_ROLE_CHECK)."""
    engine = create_engine(
        config.owner_database_url(),
        poolclass=NullPool,
        hide_parameters=True,
        connect_args={
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
            "application_name": OWNER_APPLICATION_NAME,
        },
    )
    event.listen(engine, "connect", _refuse_privileged_owner_role)
    return engine
