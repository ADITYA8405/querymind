"""Connection-time checks of the PostgreSQL role a connection actually runs as.

All three QueryMind engines attach one of these checks to their "connect"
event, so it runs on every new DBAPI connection (pooled or not) before the
connection is handed to any code:

    runtime   app/database/session.py   create_app_engine()     querymind_app
    owner     app/database/session.py   create_owner_engine()   querymind_owner
    query     app/services/query_executor.py  create_query_engine()  querymind_readonly

The facts are read from the catalog for current_user (not from the configured
user name), in one query:

* attributes:   SUPERUSER, CREATEDB, CREATEROLE, REPLICATION, BYPASSRLS
* memberships:  every other role current_user belongs to, directly, through
                other roles, or without INHERIT (pg_has_role 'MEMBER' counts
                SET ROLE targets too). Predefined pg_* roles included. No
                QueryMind role is ever a member of anything (the role scripts
                refuse such roles), so any membership is unexpected.
* database:     current_user owns, or can act as the owner of, the database
* objects:      ... schema public or querymind_internal, a relation in them,
                or a function in them
* switched:     session_user differs from current_user (the connection signed
                in as one role and runs as another)

The query executor also re-runs ROLE_CHECK_SQL with the same rules on every
query, inside its read-only transaction and before the query's SQL is sent,
so a change made while a connection sits in its pool is caught at the next
query.

On a violation the DBAPI connection is closed unused and the role-specific
error is raised; nothing secret is logged (predefined role names are fixed
PostgreSQL names; other role names are only counted).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_SCHEMAS = "ARRAY['public', 'querymind_internal']::pg_catalog.text[]"

ROLE_CHECK_SQL = f"""
SELECT pg_catalog.array_remove(ARRAY[
         CASE WHEN r.rolsuper THEN 'SUPERUSER' END,
         CASE WHEN r.rolcreatedb THEN 'CREATEDB' END,
         CASE WHEN r.rolcreaterole THEN 'CREATEROLE' END,
         CASE WHEN r.rolreplication THEN 'REPLICATION' END,
         CASE WHEN r.rolbypassrls THEN 'BYPASSRLS' END], NULL)::pg_catalog.text[],
       (SELECT pg_catalog.array_agg(m.rolname::pg_catalog.text ORDER BY m.rolname)
          FROM pg_catalog.pg_roles m
          WHERE m.oid <> r.oid AND pg_catalog.pg_has_role(r.oid, m.oid, 'MEMBER')),
       pg_catalog.pg_has_role(r.oid, d.datdba, 'MEMBER'),
       EXISTS (SELECT FROM pg_catalog.pg_namespace n
               WHERE n.nspname = ANY ({_SCHEMAS}) AND pg_catalog.pg_has_role(r.oid, n.nspowner, 'MEMBER'))
       OR EXISTS (SELECT FROM pg_catalog.pg_class c
                  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                  WHERE n.nspname = ANY ({_SCHEMAS}) AND pg_catalog.pg_has_role(r.oid, c.relowner, 'MEMBER'))
       OR EXISTS (SELECT FROM pg_catalog.pg_proc p
                  JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
                  WHERE n.nspname = ANY ({_SCHEMAS}) AND pg_catalog.pg_has_role(r.oid, p.proowner, 'MEMBER')),
       pg_catalog.session_user() <> pg_catalog.current_user()
FROM pg_catalog.pg_roles r, pg_catalog.pg_database d
WHERE r.rolname = pg_catalog.current_user() AND d.datname = pg_catalog.current_database()
"""


@dataclass(frozen=True)
class RoleFacts:
    attributes: tuple[str, ...]
    memberships: tuple[str, ...]
    owns_database: bool
    owns_objects: bool
    switched: bool


class RoleCheckUnavailable(RuntimeError):
    """The connected role could not be inspected; treated as unsafe."""


def inspect_connected_role(dbapi_connection) -> RoleFacts:
    """Read the facts above on a fresh DBAPI connection and end the implicit
    transaction. Closes the connection if the check itself fails."""
    try:
        with dbapi_connection.cursor() as cursor:
            cursor.execute(ROLE_CHECK_SQL)
            row = cursor.fetchone()
        dbapi_connection.rollback()
    except Exception:
        dbapi_connection.close()
        raise
    if row is None:  # current_user not visible in pg_roles: cannot prove it is safe
        dbapi_connection.close()
        raise RoleCheckUnavailable("Could not verify the connected database role.")
    return facts_from_row(row)


def facts_from_row(row) -> RoleFacts:
    """RoleFacts from one row of ROLE_CHECK_SQL (also used by the query
    executor's per-query check, inside its own transaction)."""
    if row is None:
        raise RoleCheckUnavailable("Could not verify the connected database role.")
    attributes, memberships, owns_database, owns_objects, switched = row
    return RoleFacts(tuple(attributes or ()), tuple(memberships or ()), bool(owns_database),
                     bool(owns_objects), bool(switched))


def membership_reason(memberships: tuple[str, ...]) -> str:
    predefined = [name for name in memberships if name.startswith("pg_")]
    others = len(memberships) - len(predefined)
    parts = []
    if predefined:
        parts.append("predefined roles " + ", ".join(predefined))
    if others:
        parts.append(f"{others} other role(s)")
    return "is a member of " + " and ".join(parts)


def refusal_reason(facts: RoleFacts, *, may_own_objects: bool) -> str | None:
    """Why this connection must not be used, or None. Only the owner role may
    own QueryMind's schemas and relations; no role may own the database."""
    if facts.switched:
        return "runs as a different role than it signed in as"
    if facts.attributes:
        return "has prohibited role attributes: " + ", ".join(facts.attributes)
    if facts.owns_database:  # before memberships: a database owner is implicitly in pg_database_owner
        return "owns the database"
    if facts.memberships:
        return membership_reason(facts.memberships)
    if facts.owns_objects and not may_own_objects:
        return "owns QueryMind's schemas, tables or functions"
    return None


def refuse(dbapi_connection, setting: str, reason: str, error_class: type[Exception], advice: str):
    """Close the connection unused, log without secrets, and raise."""
    dbapi_connection.close()
    logger.error("Database connection refused: the %s role %s", setting, reason)
    raise error_class(f"The database role ({setting}) {reason}. {advice}")
