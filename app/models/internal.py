"""QueryMind's own bookkeeping tables, kept apart from the analytics schema.

These models use InternalBase, whose metadata is separate from app.models.Base.
That separation is a security boundary, not tidiness: SchemaService builds the
Gemini schema context and SqlValidator's allowed tables from Base.metadata, so
anything registered there could be described to the model and queried by
generated SQL. Nothing here is (or may be) imported by app.models.

The tables live in the querymind_internal schema. The validator only accepts
the public schema, and the read-only query role has no USAGE on this one.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    DDL,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Text,
    event,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.models.base import NAMING_CONVENTION

INTERNAL_SCHEMA = "querymind_internal"

APPROVAL_STATUSES = ("pending", "executing", "succeeded", "failed")


class InternalBase(DeclarativeBase):
    metadata = MetaData(schema=INTERNAL_SCHEMA, naming_convention=NAMING_CONVENTION)


# Lower-case printable ASCII, one "@", no spaces: the same rule as
# app/auth/accounts.py normalise_email(). ASCII only, so PostgreSQL's lower()
# and Python's str.lower() always agree.
EMAIL_CHECK = (
    "char_length(email) BETWEEN 3 AND 254 AND octet_length(email) = char_length(email) "
    "AND email = lower(email) AND email ~ '^[!-?A-~]+@[!-?A-~]+$'"
)


class User(InternalBase):
    """A QueryMind account. Created and changed only by the operator command
    (python -m app.auth.manage, owner role); the runtime role may only read
    the columns it needs to sign people in."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(EMAIL_CHECK, name="email_normalised"),
        CheckConstraint("password_hash LIKE '$argon2id$%'", name="password_hash_argon2id"),
        CheckConstraint("display_name IS NULL OR char_length(display_name) BETWEEN 1 AND 100",
                        name="display_name_length"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    email: Mapped[str] = mapped_column(Text, unique=True)
    display_name: Mapped[str | None] = mapped_column(Text)
    password_hash: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(server_default=text("true"))
    password_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UserSession(InternalBase):
    """A signed-in browser. Only SHA-256 of the session token is stored; the
    token itself exists only in the user's cookie."""

    __tablename__ = "user_sessions"
    __table_args__ = (
        CheckConstraint("octet_length(token_hash) = 32", name="token_hash_sha256"),
        CheckConstraint("expires_at > created_at", name="expires_after_created"),
        CheckConstraint("revoked_at IS NULL OR revoked_at >= created_at", name="revoked_after_created"),
        Index("ix_user_sessions_active_user_id", "user_id", postgresql_where=text("revoked_at IS NULL")),
        Index("ix_user_sessions_expires_at", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey(f"{INTERNAL_SCHEMA}.users.id", ondelete="CASCADE"))
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LoginThrottle(InternalBase):
    """Sign-in attempts per key in a fixed window. A key is an HMAC of the
    submitted email or the client address: neither is stored in clear."""

    __tablename__ = "login_throttle"
    __table_args__ = (
        CheckConstraint("octet_length(key_hash) = 32", name="key_hash_length"),
        CheckConstraint("attempts >= 0", name="attempts_not_negative"),
        Index("ix_login_throttle_window_start", "window_start"),
    )

    key_hash: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer)


class QueryApproval(InternalBase):
    """One proposed, validated query awaiting (or after) a single approved run.

    The token's signature covers id, user_id, nonce, the SHA-256 of sql,
    row_limit, expires_at and tables, so changing any of them here invalidates
    the token. consumed_at is set once, atomically, when execution starts.

    The trigger below (also created by migration b7d2e4a91c3f) makes those
    rules hold for every database role, not only for the application code.
    """

    __tablename__ = "query_approvals"
    __table_args__ = (
        CheckConstraint("row_limit BETWEEN 1 AND 10000", name="row_limit_range"),
        CheckConstraint("expires_at > created_at", name="expires_after_created"),
        CheckConstraint(
            "status IN ('pending', 'executing', 'succeeded', 'failed')", name="status_valid"
        ),
        CheckConstraint(
            "(status = 'pending') = (consumed_at IS NULL)", name="consumed_iff_not_pending"
        ),
        Index("ix_query_approvals_user_id_created_at", "user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    # The owner: only this user can consume it. Bound into the token's HMAC.
    # RESTRICT: accounts are disabled, not deleted, so their history stays.
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey(f"{INTERNAL_SCHEMA}.users.id", ondelete="RESTRICT"))
    nonce: Mapped[str] = mapped_column(String(64), unique=True)
    sql: Mapped[str] = mapped_column(Text)
    row_limit: Mapped[int] = mapped_column(Integer)
    tables: Mapped[list[str]] = mapped_column(ARRAY(Text))
    limit_adjusted: Mapped[bool]
    question: Mapped[str] = mapped_column(Text)
    explanation: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    error_code: Mapped[str | None] = mapped_column(String(64))
    row_count: Mapped[int | None] = mapped_column(Integer)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# --------------------------------------------------------------------------
# State guard for approvals (same SQL as migration b7d2e4a91c3f)
# --------------------------------------------------------------------------
# For every role, including the owner: the signed fields, owner and question
# never change; consumed_at is set once and never cleared or moved; status
# only moves forward pending -> executing -> succeeded | failed. So a used
# approval can never be made usable again, even by a compromised runtime role
# that holds UPDATE (consumed_at, status).

APPROVAL_GUARD_FUNCTION = f"{INTERNAL_SCHEMA}.query_approvals_guard"

APPROVAL_GUARD_FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION {APPROVAL_GUARD_FUNCTION}() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $guard$
BEGIN
  IF ROW(NEW.id, NEW.user_id, NEW.nonce, NEW.sql, NEW.row_limit, NEW.tables, NEW.limit_adjusted,
         NEW.question, NEW.explanation, NEW.created_at, NEW.expires_at)
     IS DISTINCT FROM
     ROW(OLD.id, OLD.user_id, OLD.nonce, OLD.sql, OLD.row_limit, OLD.tables, OLD.limit_adjusted,
         OLD.question, OLD.explanation, OLD.created_at, OLD.expires_at) THEN
    RAISE EXCEPTION 'query_approvals: approved fields are immutable' USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.consumed_at IS NOT NULL AND NEW.consumed_at IS DISTINCT FROM OLD.consumed_at THEN
    RAISE EXCEPTION 'query_approvals: a consumed approval cannot be reset' USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
       (OLD.status = 'pending' AND NEW.status = 'executing')
       OR (OLD.status = 'executing' AND NEW.status IN ('succeeded', 'failed'))) THEN
    RAISE EXCEPTION 'query_approvals: invalid status transition' USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.status IN ('succeeded', 'failed') AND ROW(NEW.error_code, NEW.row_count, NEW.finished_at)
       IS DISTINCT FROM ROW(OLD.error_code, OLD.row_count, OLD.finished_at) THEN
    RAISE EXCEPTION 'query_approvals: a finished approval cannot be changed' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$guard$
"""

APPROVAL_GUARD_TRIGGER_SQL = (
    f"CREATE TRIGGER query_approvals_guard BEFORE UPDATE ON {INTERNAL_SCHEMA}.query_approvals "
    f"FOR EACH ROW EXECUTE FUNCTION {APPROVAL_GUARD_FUNCTION}()"
)

# create_all()/drop_all() (tests) build the same guard as the migration.
event.listen(QueryApproval.__table__, "after_create", DDL(APPROVAL_GUARD_FUNCTION_SQL))
event.listen(QueryApproval.__table__, "after_create", DDL(APPROVAL_GUARD_TRIGGER_SQL))
event.listen(QueryApproval.__table__, "after_drop", DDL(f"DROP FUNCTION IF EXISTS {APPROVAL_GUARD_FUNCTION}()"))
