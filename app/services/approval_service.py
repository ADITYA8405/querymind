"""Signed, one-time approvals for validated queries.

A proposal that passed SqlValidator is stored in querymind_internal.query_approvals
for the signed-in user who asked, and that user receives a token:

    v2.<approval_id>.<signature>

signature = HMAC-SHA256(QUERY_APPROVAL_SECRET, canonical JSON of)
    domain, version, approval id, owner's user id, nonce, SHA-256 of the exact
    validated SQL, row limit, expiry (UTC microseconds) and the validated
    table list.

The SQL itself never travels in the token and is never accepted from a client:
execution reads it from the stored record. The signature is recomputed from
the stored record, so a token for another approval, a different key, or a
record whose owner, SQL, limit, tables, nonce or expiry was changed are all
refused. v1 tokens (before approvals had owners) are not accepted at all.

Issuing is repeatable: with an approval_id that is already stored, issue()
signs the stored record again, which gives the same token, so a caller whose
first attempt was lost gets that approval back and never a second one. It is
refused unless owner, SQL, limit and tables are the same.

Ownership: only the user who received the approval can consume it. The row is
selected and locked with `id = :id AND user_id = :user`, so another user's
approval is never even locked, let alone consumed: a copied token used by
someone else is refused exactly like an unknown one (no hint that it exists).

Consumption is one transaction: lock the row (SELECT ... FOR UPDATE), verify
the signature, check it is unused and unexpired by the database clock, and mark
it consumed. Concurrent requests for the same approval serialise on the row
lock, so exactly one can consume it, across workers and restarts. Once
consumed it never runs again, whatever happens next (the table's trigger also
refuses to reset it, for every database role).

Logs carry approval ids and reason codes only: never tokens, the secret,
signatures or SQL.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import DateTime, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core import config
from app.models.internal import QueryApproval
from app.services.sql_validator import ValidatedQuery

logger = logging.getLogger(__name__)

TOKEN_VERSION = "v2"
SIGNING_DOMAIN = "querymind.query-approval"
MIN_SECRET_BYTES = 32
MIN_SECRET_DISTINCT_CHARS = 16
MAX_TOKEN_LENGTH = 128
TTL_MIN_SECONDS = 60
TTL_MAX_SECONDS = 3600
_PLACEHOLDER_MARKERS = ("change-me", "changeme", "change_me", "placeholder", "example", "your-", "your_", "replace")
_TOKEN_PATTERN = re.compile(
    r"v2\.([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.([A-Za-z0-9_-]{43})"
)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _db_now():
    """The database's clock (not the transaction start time), so every worker
    agrees on expiry and a wait for a row lock is not counted as 'before'."""
    return func.clock_timestamp(type_=DateTime(timezone=True))


# --------------------------------------------------------------------------
# Errors: `code` is stable, `message` is fixed text safe to show a client.
# --------------------------------------------------------------------------

class ApprovalError(Exception):
    code = "approval_error"
    message = "The approval could not be processed."

    def __init__(self) -> None:
        super().__init__(self.message)


class ApprovalConfigError(ApprovalError):
    code = "approval_not_configured"
    message = "Query approvals are not configured on this server."


class InvalidApprovalError(ApprovalError):
    code = "invalid_approval"
    message = "The approval token is not valid."


class ApprovalExpiredError(ApprovalError):
    code = "approval_expired"
    message = "The approval has expired. Create a new proposal."


class ApprovalAlreadyUsedError(ApprovalError):
    code = "approval_already_used"
    message = "The approval has already been used. Create a new proposal."


class ApprovalRevalidationError(ApprovalError):
    code = "approval_no_longer_valid"
    message = "The approved query no longer passes validation. Create a new proposal."


class ApprovalStoreError(ApprovalError):
    code = "approval_store_unavailable"
    message = "Approvals are temporarily unavailable."


# --------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class IssuedApproval:
    approval_id: uuid.UUID
    token: str  # bearer credential: never log it
    expires_at: datetime


@dataclass(frozen=True)
class ConsumedApproval:
    approval_id: uuid.UUID
    sql: str
    row_limit: int
    tables: tuple[str, ...]
    limit_adjusted: bool


# --------------------------------------------------------------------------
# Key and signature
# --------------------------------------------------------------------------

def load_signing_key(raw: object) -> bytes:
    """The HMAC key, or ApprovalConfigError. The reason is logged, never the value."""
    if not isinstance(raw, str) or not raw.strip():
        reason = "missing"
    elif len(raw.encode()) < MIN_SECRET_BYTES:
        reason = f"shorter than {MIN_SECRET_BYTES} bytes"
    elif any(marker in raw.lower() for marker in _PLACEHOLDER_MARKERS):
        reason = "looks like a placeholder"
    elif len(set(raw)) < MIN_SECRET_DISTINCT_CHARS:
        reason = "too few distinct characters to be random"
    else:
        return raw.encode()
    logger.error("QUERY_APPROVAL_SECRET is unusable (%s); approvals are disabled", reason)
    raise ApprovalConfigError()


def _epoch_microseconds(moment: datetime) -> int:
    if moment.tzinfo is None:
        raise ValueError("expires_at must be timezone-aware")
    return (moment - _EPOCH) // timedelta(microseconds=1)


def sign_approval(
    key: bytes,
    *,
    approval_id: uuid.UUID,
    user_id: uuid.UUID,
    nonce: str,
    sql: str,
    row_limit: int,
    expires_at: datetime,
    tables: Sequence[str],
) -> bytes:
    """HMAC-SHA256 over a canonical serialisation of every execution-critical field."""
    if type(user_id) is not uuid.UUID:
        raise TypeError("user_id must be a UUID")
    payload = {
        "domain": SIGNING_DOMAIN,
        "version": TOKEN_VERSION,
        "approval_id": str(approval_id),
        "user_id": str(user_id),
        "nonce": nonce,
        "sql_sha256": hashlib.sha256(sql.encode("utf-8")).hexdigest(),
        "row_limit": row_limit,
        "expires_at_us": _epoch_microseconds(expires_at),
        "tables": list(tables),
    }
    message = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hmac.new(key, message.encode("ascii"), hashlib.sha256).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _format_token(approval_id: uuid.UUID, signature: bytes) -> str:
    return f"{TOKEN_VERSION}.{approval_id}.{_b64(signature)}"


def parse_token(token: object) -> tuple[uuid.UUID, bytes]:
    """(approval id, signature) from a well-formed v2 token, or InvalidApprovalError."""
    if not isinstance(token, str) or len(token) > MAX_TOKEN_LENGTH:
        raise InvalidApprovalError()
    match = _TOKEN_PATTERN.fullmatch(token)
    if match is None:
        logger.info("Approval refused: malformed or unknown-version token")
        raise InvalidApprovalError()
    signature = base64.urlsafe_b64decode(match.group(2) + "=")
    # Only canonical encodings: no alternative spellings of the same token.
    if _b64(signature) != match.group(2):
        raise InvalidApprovalError()
    return uuid.UUID(match.group(1)), signature


# --------------------------------------------------------------------------
# Service
# --------------------------------------------------------------------------

class ApprovalService:
    """Stores approvals with the application's session factory (never the
    read-only query role, which cannot see querymind_internal)."""

    def __init__(self, session_factory: sessionmaker[Session], *, ttl_seconds: int | None = None) -> None:
        ttl = config.QUERY_APPROVAL_TTL_SECONDS if ttl_seconds is None else ttl_seconds
        if type(ttl) is not int or not TTL_MIN_SECONDS <= ttl <= TTL_MAX_SECONDS:
            raise ValueError(f"ttl_seconds must be from {TTL_MIN_SECONDS} to {TTL_MAX_SECONDS}")
        self._session_factory = session_factory
        self._ttl = ttl

    def ensure_configured(self) -> None:
        """Raise ApprovalConfigError unless a usable signing secret is set."""
        self._key()

    def issue(self, validated: ValidatedQuery, *, user_id: uuid.UUID, question: str, explanation: str,
              approval_id: uuid.UUID | None = None) -> IssuedApproval:
        """Store an approval and return its token. The same `approval_id` always
        means the same approval, however often or concurrently it is issued."""
        if type(validated) is not ValidatedQuery:
            raise TypeError("Only a ValidatedQuery can be approved.")
        _check_user_id(user_id)
        key = self._key()
        approval_id = approval_id or uuid.uuid4()
        try:
            with self._session_factory() as session, session.begin():
                stored = session.execute(
                    insert(QueryApproval)
                    .values(
                        id=approval_id,
                        user_id=user_id,
                        nonce=_b64(secrets.token_bytes(32)),
                        sql=validated.sql,
                        row_limit=validated.row_limit,
                        tables=list(validated.tables),
                        limit_adjusted=validated.limit_adjusted,
                        question=question,
                        explanation=explanation,
                        # Database clock, like the expiry check in consume().
                        expires_at=_db_now() + timedelta(seconds=self._ttl),
                    )
                    # Waits for a concurrent insert of the same id to commit.
                    .on_conflict_do_nothing(index_elements=[QueryApproval.id])
                    .returning(QueryApproval.nonce, QueryApproval.expires_at)
                ).one_or_none()
                if stored is None:  # issued before
                    stored = session.execute(
                        select(QueryApproval.nonce, QueryApproval.expires_at).where(
                            QueryApproval.id == approval_id,
                            QueryApproval.user_id == user_id,
                            QueryApproval.sql == validated.sql,
                            QueryApproval.row_limit == validated.row_limit,
                            QueryApproval.tables == list(validated.tables),
                        )
                    ).one_or_none()
                    if stored is None:
                        logger.warning("Approval %s not issued again: it differs from the stored one", approval_id)
                        raise ApprovalRevalidationError()
        except SQLAlchemyError as exc:
            # Type only: the exception text would include the SQL being stored.
            logger.error("Could not store approval %s: %s", approval_id, type(exc).__name__)
            raise ApprovalStoreError() from None

        signature = sign_approval(
            key,
            approval_id=approval_id,
            user_id=user_id,
            nonce=stored.nonce,
            sql=validated.sql,
            row_limit=validated.row_limit,
            expires_at=stored.expires_at,
            tables=validated.tables,
        )
        logger.info("Approval %s issued to user %s", approval_id, user_id)
        return IssuedApproval(approval_id, _format_token(approval_id, signature), stored.expires_at)

    def consume(self, token: object, *, user_id: uuid.UUID) -> ConsumedApproval:
        """Verify the token against its stored record and mark it used, atomically.

        Nothing is consumed (or locked) unless the approval belongs to
        `user_id`; nothing is consumed unless the signature matches, the
        approval is unused and it has not expired (database clock). Once this
        returns, the approval is permanently used, even if execution later fails.
        """
        _check_user_id(user_id)
        key = self._key()
        approval_id, signature = parse_token(token)
        try:
            with self._session_factory() as session, session.begin():
                # The owner is part of the lock's WHERE clause: PostgreSQL locks
                # only rows that pass it, so another user's row stays untouched.
                record = session.scalars(
                    select(QueryApproval)
                    .where(QueryApproval.id == approval_id, QueryApproval.user_id == user_id)
                    .with_for_update()
                ).one_or_none()
                if record is None:
                    logger.info("Approval %s refused: no such approval for user %s", approval_id, user_id)
                    raise InvalidApprovalError()

                expected = sign_approval(
                    key,
                    approval_id=record.id,
                    user_id=record.user_id,
                    nonce=record.nonce,
                    sql=record.sql,
                    row_limit=record.row_limit,
                    expires_at=record.expires_at,
                    tables=record.tables,
                )
                if not hmac.compare_digest(expected, signature):
                    logger.warning("Approval %s refused: signature mismatch", approval_id)
                    raise InvalidApprovalError()
                if record.consumed_at is not None:
                    logger.info("Approval %s refused: already used", approval_id)
                    raise ApprovalAlreadyUsedError()

                consumed_id = session.execute(
                    update(QueryApproval)
                    .where(
                        QueryApproval.id == approval_id,
                        QueryApproval.user_id == user_id,
                        QueryApproval.consumed_at.is_(None),
                        QueryApproval.expires_at > _db_now(),
                    )
                    .values(consumed_at=_db_now(), status="executing")
                    .returning(QueryApproval.id)
                ).scalar_one_or_none()
                if consumed_id is None:  # the row is locked, so only expiry can explain this
                    logger.info("Approval %s refused: expired", approval_id)
                    raise ApprovalExpiredError()

                consumed = ConsumedApproval(
                    approval_id=record.id,
                    sql=record.sql,
                    row_limit=record.row_limit,
                    tables=tuple(record.tables),
                    limit_adjusted=record.limit_adjusted,
                )
        except ApprovalError:
            raise
        except SQLAlchemyError as exc:
            logger.error("Could not consume approval %s: %s", approval_id, type(exc).__name__)
            raise ApprovalStoreError() from None
        logger.info("Approval %s consumed", approval_id)
        return consumed

    def record_outcome(
        self,
        approval_id: uuid.UUID,
        *,
        user_id: uuid.UUID,
        succeeded: bool,
        error_code: str | None = None,
        row_count: int | None = None,
    ) -> None:
        """Best effort audit of a consumed approval. Never raises: the approval
        is already used either way, and the caller's result must not be lost."""
        try:
            with self._session_factory() as session, session.begin():
                session.execute(
                    update(QueryApproval)
                    .where(QueryApproval.id == approval_id, QueryApproval.user_id == user_id,
                           QueryApproval.status == "executing")
                    .values(
                        status="succeeded" if succeeded else "failed",
                        error_code=error_code,
                        row_count=row_count,
                        finished_at=_db_now(),
                    )
                )
        except SQLAlchemyError as exc:
            logger.error("Could not record outcome of approval %s: %s", approval_id, type(exc).__name__)

    def _key(self) -> bytes:
        return load_signing_key(config.QUERY_APPROVAL_SECRET)


def _check_user_id(user_id: object) -> None:
    if type(user_id) is not uuid.UUID:
        raise TypeError("user_id must be the signed-in user's UUID")
