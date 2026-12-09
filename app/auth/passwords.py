"""Argon2id password hashing and the password policy.

Parameters are pinned (RFC 9106 "low memory" profile: 3 passes, 64 MiB,
4 lanes), so a library upgrade cannot silently change them. Hashes carry their
own parameters; the operator command re-hashes when they change
(needs_rehash). Logins never re-hash: the runtime role cannot write hashes.

Hashing is deliberately expensive, so each process runs at most
MAX_CONCURRENT_HASHES at once; a request that cannot get a slot in time is
refused (AuthBusyError) instead of queueing without bound.
"""

from __future__ import annotations

import functools
import secrets
import threading

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

TIME_COST = 3
MEMORY_COST_KIB = 64 * 1024
PARALLELISM = 4
HASH_LENGTH = 32
SALT_LENGTH = 16

PASSWORD_MIN_LENGTH = 15  # NIST SP 800-63B rev. 4, password as the only factor
PASSWORD_MAX_LENGTH = 256
LOGIN_PASSWORD_MAX_LENGTH = 1024  # what a login request may carry at all

MAX_CONCURRENT_HASHES = 2
HASH_SLOT_TIMEOUT_SECONDS = 10

_hasher = PasswordHasher(
    time_cost=TIME_COST,
    memory_cost=MEMORY_COST_KIB,
    parallelism=PARALLELISM,
    hash_len=HASH_LENGTH,
    salt_len=SALT_LENGTH,
    type=Type.ID,
)
_slots = threading.BoundedSemaphore(MAX_CONCURRENT_HASHES)


class PasswordPolicyError(ValueError):
    """The password does not meet the policy. The message never contains it."""


class AuthBusyError(Exception):
    """No hashing slot became free in time."""


def check_password_policy(password: object) -> str:
    """The password, if it is a string of 15-256 characters, else PasswordPolicyError.
    No composition rules: length is what matters."""
    if not isinstance(password, str):
        raise PasswordPolicyError("The password must be text.")
    if not PASSWORD_MIN_LENGTH <= len(password) <= PASSWORD_MAX_LENGTH:
        raise PasswordPolicyError(
            f"The password must be {PASSWORD_MIN_LENGTH} to {PASSWORD_MAX_LENGTH} characters long.")
    if "\x00" in password:
        raise PasswordPolicyError("The password must not contain NUL characters.")
    return password


class _Slot:
    def __enter__(self):
        if not _slots.acquire(timeout=HASH_SLOT_TIMEOUT_SECONDS):
            raise AuthBusyError()
        return self

    def __exit__(self, *exc):
        _slots.release()
        return False


def hash_password(password: str) -> str:
    """An Argon2id hash of a password that meets the policy."""
    check_password_policy(password)
    with _Slot():
        return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    """True only if `password` matches `password_hash`. Never raises for a
    wrong password or a malformed hash."""
    if not isinstance(password, str) or not isinstance(password_hash, str):
        return False
    with _Slot():
        try:
            return _hasher.verify(password_hash, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False


@functools.cache
def _dummy_hash() -> str:
    with _Slot():
        return _hasher.hash(secrets.token_urlsafe(32))


def verify_against_dummy(password: str) -> None:
    """Spend the same work as a real verification (unknown or disabled
    accounts), so response time does not reveal whether an account exists."""
    verify_password(_dummy_hash(), password if isinstance(password, str) else "")


def needs_rehash(password_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True
