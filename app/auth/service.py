"""Sign-in, session lookup, sign-out and login throttling.

Runs on the runtime connection (querymind_app), which may read the columns
of users it needs, add and touch sessions, and count sign-in attempts. It
cannot create accounts or change password hashes (scripts/app_role.sql).

Sessions are opaque: 32 random bytes, sent to the browser once as the cookie
value (base64url) and stored only as SHA-256. A session is valid while it is
not revoked, younger than the absolute lifetime, used within the idle timeout
(database clock), its user is active, and the password has not changed since
it was created. Signing in always creates a new session and revokes the one
the browser presented, if any (no fixation).

CSRF tokens are derived from the session token with HMAC, so they need no
storage and change whenever the session does.

Throttling counts every attempt, before the password is checked, per
submitted email (whether or not the account exists) and per client address,
in fixed 15-minute windows kept in PostgreSQL (shared by all workers). A
successful sign-in clears the email's counter, not the address's.

Logs carry user and session ids only: never emails, passwords, tokens or hashes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import DateTime, and_, case, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.auth.accounts import AccountError, normalise_email
from app.auth.passwords import LOGIN_PASSWORD_MAX_LENGTH, verify_against_dummy, verify_password
from app.core.config import AuthSettings
from app.models.internal import LoginThrottle, User, UserSession

logger = logging.getLogger(__name__)

TOKEN_BYTES = 32
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
CSRF_DOMAIN = b"querymind.csrf.v1\x00"
THROTTLE_DOMAIN = b"querymind.throttle.v1\x00"
THROTTLE_WINDOW = timedelta(minutes=15)
ACCOUNT_ATTEMPT_LIMIT = 5
ADDRESS_ATTEMPT_LIMIT = 30
TOUCH_INTERVAL = timedelta(seconds=60)


# --------------------------------------------------------------------------
# Errors: fixed, client-safe text. Never says whether an account exists.
# --------------------------------------------------------------------------

class AuthError(Exception):
    status = 400
    code = "auth_error"
    message = "The request could not be authenticated."

    def __init__(self) -> None:
        super().__init__(self.message)


class AuthNotConfiguredError(AuthError):
    status, code = 503, "auth_not_configured"
    message = "Sign-in is not configured on this server."


class AuthUnavailableError(AuthError):
    status, code = 503, "auth_unavailable"
    message = "Sign-in is temporarily unavailable. Try again shortly."


class InvalidCredentialsError(AuthError):
    status, code = 401, "invalid_credentials"
    message = "The email or password is incorrect."


class TooManyAttemptsError(AuthError):
    status, code = 429, "too_many_attempts"
    message = "Too many sign-in attempts. Wait 15 minutes, then try again."


class NotAuthenticatedError(AuthError):
    status, code = 401, "not_authenticated"
    message = "Sign in to continue."


class SessionExpiredError(NotAuthenticatedError):
    code = "session_expired"
    message = "Your session has ended. Sign in again."


class CsrfError(AuthError):
    status, code = 403, "csrf_failed"
    message = "The request could not be verified. Reload the page and try again."


class OriginNotAllowedError(AuthError):
    status, code = 403, "origin_not_allowed"
    message = "Requests must come from the QueryMind page."


# --------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class CurrentUser:
    id: uuid.UUID
    email: str
    display_name: str | None


@dataclass(frozen=True)
class AuthenticatedSession:
    session_id: uuid.UUID
    user: CurrentUser
    expires_at: datetime
    idle_expires_at: datetime
    token: str = field(repr=False)  # the cookie value: never log


# --------------------------------------------------------------------------
# Tokens
# --------------------------------------------------------------------------

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def decode_session_token(token: object) -> bytes | None:
    """The token's 32 bytes, or None unless it is a canonical cookie value."""
    if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
        return None
    raw = base64.urlsafe_b64decode(token + "=")
    return raw if _b64(raw) == token else None


def token_hash(raw: bytes) -> bytes:
    return hashlib.sha256(raw).digest()


def _db_now():
    return func.clock_timestamp(type_=DateTime(timezone=True))


class AuthService:
    def __init__(self, session_factory: sessionmaker[Session], settings: AuthSettings) -> None:
        if not settings.secret:
            raise AuthNotConfiguredError()
        self._session_factory = session_factory
        self._settings = settings

    @property
    def settings(self) -> AuthSettings:
        return self._settings

    # ---------------------------------------------------------------- CSRF

    def csrf_token(self, session_token: str) -> str:
        raw = decode_session_token(session_token)
        if raw is None:
            raise ValueError("not a session token")
        return _b64(hmac.new(self._settings.secret, CSRF_DOMAIN + raw, hashlib.sha256).digest())

    def csrf_matches(self, session_token: str, presented: object) -> bool:
        if not isinstance(presented, str) or len(presented) > 128:
            return False
        return hmac.compare_digest(self.csrf_token(session_token).encode(), presented.encode("utf-8", "replace"))

    # ---------------------------------------------------------------- sign-in

    def login(self, email: object, password: object, *, client_address: str,
              presented_token: str | None = None) -> AuthenticatedSession:
        """A new session for valid credentials, else InvalidCredentialsError
        (the same for unknown, disabled or wrong) or TooManyAttemptsError."""
        if not isinstance(password, str) or len(password) > LOGIN_PASSWORD_MAX_LENGTH:
            password = ""
        try:
            normalised = normalise_email(email)
        except AccountError:
            normalised = None
        account_key = self._throttle_key(b"email", (normalised or str(email).strip().lower())[:320])
        address_key = self._throttle_key(b"addr", client_address[:64])

        try:
            self._count_attempt(account_key, address_key)
            user = None
            if normalised is not None:
                with self._session_factory() as session:
                    user = session.execute(
                        select(User.id, User.email, User.display_name, User.password_hash, User.is_active)
                        .where(User.email == normalised)
                    ).one_or_none()
        except SQLAlchemyError as exc:
            logger.error("Sign-in store error: %s", type(exc).__name__)
            raise AuthUnavailableError() from None

        # Outside any transaction: hashing is slow and must not hold a connection.
        if user is None or not user.is_active:
            verify_against_dummy(password)
            logger.info("Sign-in refused")
            raise InvalidCredentialsError()
        if not verify_password(user.password_hash, password):
            logger.info("Sign-in refused for user %s", user.id)
            raise InvalidCredentialsError()

        raw = secrets.token_bytes(TOKEN_BYTES)
        session_id = uuid.uuid4()
        replaced = decode_session_token(presented_token)
        try:
            with self._session_factory() as session, session.begin():
                still_valid = session.scalar(select(User.id).where(
                    User.id == user.id, User.is_active.is_(True), User.password_hash == user.password_hash))
                if still_valid is None:  # changed while the password was being checked
                    raise InvalidCredentialsError()
                session.execute(update(LoginThrottle).where(LoginThrottle.key_hash == account_key)
                                .values(attempts=0))
                if replaced is not None:
                    session.execute(update(UserSession).where(
                        UserSession.token_hash == token_hash(replaced), UserSession.revoked_at.is_(None),
                    ).values(revoked_at=_db_now()))
                expires_at, last_seen_at = session.execute(
                    insert(UserSession).values(
                        id=session_id, user_id=user.id, token_hash=token_hash(raw),
                        last_seen_at=_db_now(), expires_at=_db_now() + self._settings.absolute_lifetime,
                    ).returning(UserSession.expires_at, UserSession.last_seen_at)
                ).one()
        except SQLAlchemyError as exc:
            logger.error("Could not create a session: %s", type(exc).__name__)
            raise AuthUnavailableError() from None

        logger.info("User %s signed in (session %s)", user.id, session_id)
        return AuthenticatedSession(
            session_id=session_id,
            user=CurrentUser(user.id, user.email, user.display_name),
            expires_at=expires_at,
            idle_expires_at=min(expires_at, last_seen_at + self._settings.idle_timeout),
            token=_b64(raw),
        )

    def _throttle_key(self, kind: bytes, value: str) -> bytes:
        return hmac.new(self._settings.secret, THROTTLE_DOMAIN + kind + b"\x00" + value.encode("utf-8", "replace"),
                        hashlib.sha256).digest()

    def _count_attempt(self, account_key: bytes, address_key: bytes) -> None:
        """Count this attempt for both keys (committed even if it then fails),
        and refuse it if either is over its limit for the current window."""
        table = LoginThrottle.__table__
        window_over = table.c.window_start <= _db_now() - THROTTLE_WINDOW
        over = []
        with self._session_factory() as session, session.begin():
            for key, limit, kind in ((account_key, ACCOUNT_ATTEMPT_LIMIT, "account"),
                                     (address_key, ADDRESS_ATTEMPT_LIMIT, "address")):
                statement = pg_insert(LoginThrottle).values(key_hash=key, window_start=_db_now(), attempts=1)
                statement = statement.on_conflict_do_update(
                    index_elements=[table.c.key_hash],
                    set_={
                        # Both see the row as it was: a window that is over starts again.
                        "attempts": func.least(case((window_over, 1), else_=table.c.attempts + 1), 1_000_000),
                        "window_start": case((window_over, _db_now()), else_=table.c.window_start),
                    },
                ).returning(LoginThrottle.attempts)
                if session.scalar(statement) > limit:
                    over.append(kind)
        if over:
            logger.warning("Sign-in throttled (%s)", ", ".join(over))
            raise TooManyAttemptsError()

    # ---------------------------------------------------------------- sessions

    def resolve(self, session_token: str | None) -> AuthenticatedSession | None:
        """The live session for a cookie value, or None. Refreshes the idle
        timer at most once a minute."""
        raw = decode_session_token(session_token)
        if raw is None:
            return None
        s, u = UserSession, User
        idle_limit = _db_now() - self._settings.idle_timeout
        try:
            with self._session_factory() as session, session.begin():
                row = session.execute(
                    select(s.id, s.expires_at, s.last_seen_at, u.id.label("user_id"), u.email, u.display_name,
                           (s.last_seen_at < _db_now() - TOUCH_INTERVAL).label("stale"))
                    .join(u, u.id == s.user_id)
                    .where(and_(
                        s.token_hash == token_hash(raw),
                        s.revoked_at.is_(None),
                        s.expires_at > _db_now(),
                        s.last_seen_at > idle_limit,
                        u.is_active.is_(True),
                        u.password_changed_at <= s.created_at,
                    ))
                ).one_or_none()
                if row is None:
                    return None
                last_seen_at = row.last_seen_at
                if row.stale:
                    last_seen_at = session.scalar(
                        update(s).where(s.id == row.id, s.revoked_at.is_(None))
                        .values(last_seen_at=_db_now()).returning(s.last_seen_at)
                    ) or last_seen_at
        except SQLAlchemyError as exc:
            logger.error("Session lookup failed: %s", type(exc).__name__)
            raise AuthUnavailableError() from None
        return AuthenticatedSession(
            session_id=row.id,
            user=CurrentUser(row.user_id, row.email, row.display_name),
            expires_at=row.expires_at,
            idle_expires_at=min(row.expires_at, last_seen_at + self._settings.idle_timeout),
            token=session_token,
        )

    def logout(self, session_token: str | None) -> bool:
        """Revoke the session for this cookie value. True if one was revoked."""
        raw = decode_session_token(session_token)
        if raw is None:
            return False
        try:
            with self._session_factory() as session, session.begin():
                revoked = session.scalar(
                    update(UserSession)
                    .where(UserSession.token_hash == token_hash(raw), UserSession.revoked_at.is_(None))
                    .values(revoked_at=_db_now())
                    .returning(UserSession.id)
                )
        except SQLAlchemyError as exc:
            logger.error("Sign-out failed: %s", type(exc).__name__)
            raise AuthUnavailableError() from None
        if revoked is not None:
            logger.info("Session %s signed out", revoked)
        return revoked is not None
