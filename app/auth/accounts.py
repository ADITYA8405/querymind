"""Account operations for the operator (python -m app.auth.manage).

They run on the owner connection: the runtime role cannot create accounts,
change password hashes, or enable/disable accounts. Every change that should
end existing sign-ins (new password, disabling) revokes the user's sessions in
the same transaction, and password_changed_at also invalidates any session
created before it (app/auth/service.py checks both).
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import delete, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.auth.passwords import check_password_policy, hash_password, needs_rehash
from app.models.internal import LoginThrottle, User, UserSession

_EMAIL_RE = re.compile(r"[\x21-\x3f\x41-\x7e]+@[\x21-\x3f\x41-\x7e]+")
EMAIL_MAX_LENGTH = 254
DISPLAY_NAME_MAX_LENGTH = 100


class AccountError(Exception):
    """An operator-facing error; the message holds no password or hash."""


def normalise_email(raw: object) -> str:
    """The canonical login identifier: trimmed, lower case, printable ASCII with
    exactly one "@" (matches the users.email CHECK constraint)."""
    if not isinstance(raw, str):
        raise AccountError("The email address must be text.")
    email = raw.strip().lower()
    if not 3 <= len(email) <= EMAIL_MAX_LENGTH or not email.isascii() or not _EMAIL_RE.fullmatch(email):
        raise AccountError("Enter a valid email address (ASCII, one @, no spaces).")
    return email


def normalise_display_name(raw: str | None) -> str | None:
    if raw is None or not raw.strip():
        return None
    name = raw.strip()
    if len(name) > DISPLAY_NAME_MAX_LENGTH or any(unicodedata.category(c).startswith("C") for c in name):
        raise AccountError(f"The display name must be 1-{DISPLAY_NAME_MAX_LENGTH} printable characters.")
    return name


@dataclass(frozen=True)
class Account:
    id: uuid.UUID
    email: str
    display_name: str | None
    is_active: bool


def _now():
    return func.clock_timestamp()


def _revoke_all(session: Session, user_id: uuid.UUID) -> int:
    result = session.execute(
        update(UserSession)
        .where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
        .values(revoked_at=_now())
    )
    return result.rowcount


def _user_id(session: Session, email: str, *, lock: bool = True) -> uuid.UUID:
    statement = select(User.id).where(User.email == normalise_email(email))
    user_id = session.scalar(statement.with_for_update() if lock else statement)
    if user_id is None:
        raise AccountError("No account has that email address.")
    return user_id


def create_user(session_factory: sessionmaker[Session], email: str, password: str,
                display_name: str | None = None) -> Account:
    email = normalise_email(email)
    name = normalise_display_name(display_name)
    password_hash = hash_password(check_password_policy(password))
    user_id = uuid.uuid4()
    try:
        with session_factory() as session, session.begin():
            session.execute(insert(User).values(
                id=user_id, email=email, display_name=name, password_hash=password_hash,
                password_changed_at=_now(), created_at=_now(), updated_at=_now(),
            ))
    except IntegrityError:
        raise AccountError("An account with that email address already exists.") from None
    return Account(user_id, email, name, True)


def set_password(session_factory: sessionmaker[Session], email: str, password: str) -> int:
    """Replace the password (also how hashes are upgraded to new parameters).
    Returns the number of sessions revoked."""
    password_hash = hash_password(check_password_policy(password))
    with session_factory() as session, session.begin():
        user_id = _user_id(session, email)
        session.execute(update(User).where(User.id == user_id).values(
            password_hash=password_hash, password_changed_at=_now(), updated_at=_now()))
        return _revoke_all(session, user_id)


def set_active(session_factory: sessionmaker[Session], email: str, active: bool) -> int:
    """Enable or disable an account. Disabling revokes its sessions; returns how many."""
    with session_factory() as session, session.begin():
        user_id = _user_id(session, email)
        session.execute(update(User).where(User.id == user_id).values(is_active=active, updated_at=_now()))
        return 0 if active else _revoke_all(session, user_id)


def revoke_sessions(session_factory: sessionmaker[Session], email: str) -> int:
    with session_factory() as session, session.begin():
        return _revoke_all(session, _user_id(session, email))


def get_account(session_factory: sessionmaker[Session], email: str) -> tuple[Account, bool]:
    """The account and whether its hash uses outdated parameters."""
    with session_factory() as session:
        row = session.execute(
            select(User.id, User.email, User.display_name, User.is_active, User.password_hash)
            .where(User.email == normalise_email(email))
        ).one_or_none()
    if row is None:
        raise AccountError("No account has that email address.")
    return Account(row.id, row.email, row.display_name, row.is_active), needs_rehash(row.password_hash)


SESSION_RETENTION = timedelta(days=7)
THROTTLE_RETENTION = timedelta(days=1)


def purge_expired(session_factory: sessionmaker[Session]) -> tuple[int, int]:
    """Housekeeping only; nothing depends on it for security (expired, revoked
    and stale rows are already ignored by every check). In one transaction, on
    the owner connection, using the database clock:

    * user_sessions: deletes rows whose absolute expiry (expires_at) or
      revocation (revoked_at) is more than SESSION_RETENTION (7 days) in the
      past. A session that ended by idle timeout keeps its row until 7 days
      after its absolute expiry. Live sessions are never touched.
    * login_throttle: deletes counters whose window started more than
      THROTTLE_RETENTION (1 day) ago; windows last 15 minutes, so no active
      throttle is ever lifted early.
    * users and query_approvals are never touched.

    Returns (sessions, throttle rows) deleted. The runtime role has no DELETE
    on either table, so this only works through the operator CLI."""
    with session_factory() as session, session.begin():
        cutoff = _now() - SESSION_RETENTION
        sessions = session.execute(delete(UserSession).where(
            or_(UserSession.expires_at < cutoff, UserSession.revoked_at < cutoff))).rowcount
        throttle = session.execute(delete(LoginThrottle).where(
            LoginThrottle.window_start < _now() - THROTTLE_RETENTION)).rowcount
    return sessions, throttle
