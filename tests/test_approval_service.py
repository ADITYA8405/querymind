"""ApprovalService: signing, storage, expiry and one-time consumption.

Records live in querymind_test (querymind_internal schema). Tampering is done
as the test database's admin, after checking the connection's database, with
the table's guard trigger bypassed (session_replication_role = replica): the
point is to prove the signature catches what the trigger would refuse.
"""

import re
import secrets
import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from app.core import config
from app.models.internal import INTERNAL_SCHEMA, QueryApproval
from app.services import approval_service as aps
from app.services.approval_service import (
    ApprovalAlreadyUsedError,
    ApprovalConfigError,
    ApprovalExpiredError,
    ApprovalRevalidationError,
    ApprovalService,
    ApprovalStoreError,
    InvalidApprovalError,
    load_signing_key,
    sign_approval,
)
from app.services.sql_validator import SqlValidator, ValidatedQuery
from tests.conftest import assert_test_database, insert_user

TOKEN_RE = re.compile(r"v2\.[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\.[A-Za-z0-9_-]{43}")
SQL = "SELECT id, name FROM customers ORDER BY id"


@pytest.fixture
def approvals(session_factory, approval_secret):
    return ApprovalService(session_factory)


@pytest.fixture
def alice(session_factory):
    return insert_user(session_factory, "alice@example.com")


@pytest.fixture
def bob(session_factory):
    return insert_user(session_factory, "bob@example.com")


@pytest.fixture(scope="module")
def validated():
    return SqlValidator(max_rows=10).validate(SQL)


def issue(approvals, validated, question="Which customers?", *, user_id):
    return approvals.issue(validated, user_id=user_id, question=question, explanation="Lists customers.")


def record(session_factory, approval_id) -> QueryApproval:
    with session_factory() as session:
        return session.get(QueryApproval, approval_id)


def admin(test_engine, sql, **params):
    """Tamper with the stored record as the administrator, bypassing the trigger."""
    with test_engine.begin() as conn:
        assert_test_database(conn)
        conn.exec_driver_sql("SET LOCAL session_replication_role = replica")
        conn.execute(text(sql), params)


def resign(approval_id, session_factory) -> str:
    """A correctly signed token for the record as it is now (to test checks
    other than the signature)."""
    stored = record(session_factory, approval_id)
    signature = sign_approval(
        load_signing_key(config.QUERY_APPROVAL_SECRET),
        approval_id=stored.id, user_id=stored.user_id, nonce=stored.nonce, sql=stored.sql, row_limit=stored.row_limit,
        expires_at=stored.expires_at, tables=stored.tables,
    )
    return f"v2.{stored.id}.{aps._b64(signature)}"


# ------------------------------------------------------------ issuing


def test_issue_stores_the_validated_query_and_returns_a_signed_token(approvals, validated, session_factory, test_engine, alice):
    issued = issue(approvals, validated, user_id=alice)

    assert TOKEN_RE.fullmatch(issued.token)
    assert issued.token.split(".")[1] == str(issued.approval_id)
    stored = record(session_factory, issued.approval_id)
    assert (stored.sql, stored.row_limit, tuple(stored.tables), stored.limit_adjusted) == (
        validated.sql, 10, ("customers",), True,
    )
    assert (stored.question, stored.explanation, stored.status) == ("Which customers?", "Lists customers.", "pending")
    assert stored.consumed_at is None and len(stored.nonce) == 43
    assert stored.expires_at == issued.expires_at
    assert timedelta(seconds=599) < stored.expires_at - stored.created_at < timedelta(seconds=601)


def test_every_issue_has_a_unique_id_nonce_and_token(approvals, validated, session_factory, alice):
    issued = [issue(approvals, validated, user_id=alice) for _ in range(5)]
    assert len({i.approval_id for i in issued}) == 5
    assert len({i.token for i in issued}) == 5
    assert len({record(session_factory, i.approval_id).nonce for i in issued}) == 5


def test_issuing_the_same_approval_again_returns_the_same_token(approvals, validated, session_factory, alice):
    again = {"user_id": alice, "question": "q", "explanation": "e", "approval_id": uuid.uuid4()}
    first = approvals.issue(validated, **again)
    assert approvals.issue(validated, **again) == first
    with session_factory() as session:
        assert session.scalar(text(f"SELECT count(*) FROM {INTERNAL_SCHEMA}.query_approvals")) == 1

    approvals.consume(first.token, user_id=alice)
    assert approvals.issue(validated, **again) == first  # and it stays used
    with pytest.raises(ApprovalAlreadyUsedError):
        approvals.consume(first.token, user_id=alice)


def test_an_approval_is_never_issued_again_for_anything_else(approvals, validated, session_factory, alice, bob):
    approval_id = uuid.uuid4()
    approvals.issue(validated, user_id=alice, question="q", explanation="e", approval_id=approval_id)
    other_sql = SqlValidator(max_rows=10).validate("SELECT id FROM orders")
    other_limit = SqlValidator(max_rows=5).validate(SQL)
    for query, user in ((validated, bob), (other_sql, alice), (other_limit, alice)):
        with pytest.raises(ApprovalRevalidationError):
            approvals.issue(query, user_id=user, question="q", explanation="e", approval_id=approval_id)
    assert record(session_factory, approval_id).sql == validated.sql


def test_only_a_validated_query_can_be_issued(approvals):
    with pytest.raises(TypeError):
        approvals.issue({"sql": "SELECT 1"}, question="q", explanation="e")


@pytest.mark.parametrize("ttl", [59, 3601, 0, True, "600"])
def test_ttl_must_be_within_bounds(session_factory, ttl):
    with pytest.raises(ValueError):
        ApprovalService(session_factory, ttl_seconds=ttl)


def test_ttl_default_and_custom(session_factory, approval_secret, validated, alice):
    assert config.QUERY_APPROVAL_TTL_SECONDS == 600
    issued = issue(ApprovalService(session_factory, ttl_seconds=60), validated, user_id=alice)
    stored = record(session_factory, issued.approval_id)
    assert timedelta(seconds=59) < stored.expires_at - stored.created_at < timedelta(seconds=61)


# ------------------------------------------------------------ consuming


def test_consume_returns_the_stored_query_and_marks_it_used(approvals, validated, session_factory, alice):
    issued = issue(approvals, validated, user_id=alice)

    consumed = approvals.consume(issued.token, user_id=alice)

    assert consumed.approval_id == issued.approval_id
    assert (consumed.sql, consumed.row_limit, consumed.tables) == (validated.sql, 10, ("customers",))
    stored = record(session_factory, issued.approval_id)
    assert stored.status == "executing" and stored.consumed_at is not None


def test_an_approval_can_only_be_used_once(approvals, validated, alice):
    issued = issue(approvals, validated, user_id=alice)
    approvals.consume(issued.token, user_id=alice)

    for _ in range(3):
        with pytest.raises(ApprovalAlreadyUsedError):
            approvals.consume(issued.token, user_id=alice)


def test_concurrent_consumption_has_exactly_one_winner(approvals, validated, alice):
    issued = issue(approvals, validated, user_id=alice)
    workers = 8
    barrier = threading.Barrier(workers)
    outcomes = []
    lock = threading.Lock()

    def attempt():
        barrier.wait()
        try:
            approvals.consume(issued.token, user_id=alice)
            result = "consumed"
        except ApprovalAlreadyUsedError:
            result = "already_used"
        except Exception as exc:  # noqa: BLE001 - reported below
            result = type(exc).__name__
        with lock:
            outcomes.append(result)

    threads = [threading.Thread(target=attempt) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(outcomes) == ["already_used"] * (workers - 1) + ["consumed"]


def test_expired_approval_is_refused_and_not_consumed(approvals, validated, session_factory, test_engine, alice):
    issued = issue(approvals, validated, user_id=alice)
    admin(test_engine,
          "UPDATE querymind_internal.query_approvals "
          "SET created_at = now() - interval '20 minutes', expires_at = now() - interval '1 second' "
          "WHERE id = :id", id=issued.approval_id)
    token = resign(issued.approval_id, session_factory)  # valid signature, so expiry is what is tested

    with pytest.raises(ApprovalExpiredError):
        approvals.consume(token, user_id=alice)
    stored = record(session_factory, issued.approval_id)
    assert stored.status == "pending" and stored.consumed_at is None


def test_expiry_uses_the_database_clock(approvals, validated, session_factory, test_engine, alice):
    issued = issue(approvals, validated, user_id=alice)
    with test_engine.connect() as conn:
        db_now = conn.scalar(text("SELECT clock_timestamp()"))
    stored = record(session_factory, issued.approval_id)
    assert abs((stored.expires_at - db_now) - timedelta(seconds=600)) < timedelta(seconds=5)


# ------------------------------------------------------------ tampering


@pytest.mark.parametrize(("column", "value"), [
    ("sql", "SELECT id, name FROM customers ORDER BY id LIMIT 500"),
    ("row_limit", 11),
    ("tables", ["customers", "orders"]),
    ("nonce", "A" * 43),
    ("expires_at", None),  # moved one microsecond
])
def test_changing_any_signed_field_in_the_record_invalidates_the_token(
    approvals, validated, session_factory, test_engine, column, value, alice,
):
    issued = issue(approvals, validated, user_id=alice)
    if column == "expires_at":
        admin(test_engine, "UPDATE querymind_internal.query_approvals "
                           "SET expires_at = expires_at + interval '1 microsecond' WHERE id = :id",
              id=issued.approval_id)
    else:
        admin(test_engine, f"UPDATE querymind_internal.query_approvals SET {column} = :v WHERE id = :id",
              v=value, id=issued.approval_id)

    with pytest.raises(InvalidApprovalError):
        approvals.consume(issued.token, user_id=alice)
    assert record(session_factory, issued.approval_id).consumed_at is None


def _flip(char: str) -> str:
    return "B" if char == "A" else "A"


def token_variants(token: str, other_id: uuid.UUID):
    version, approval_id, signature = token.split(".")
    last = signature[-1]
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    # Same decoded bytes, different spelling (the 2 unused low bits of the last char).
    same_bytes = alphabet[(alphabet.index(last) & ~3) | ((alphabet.index(last) + 1) & 3)]
    return {
        "signature_first_char": f"{version}.{approval_id}.{_flip(signature[0])}{signature[1:]}",
        "signature_last_char": f"{version}.{approval_id}.{signature[:-1]}{_flip(last)}",
        "other_approval_id": f"{version}.{other_id}.{signature}",
        "old_version_v1": f"v1.{approval_id}.{signature}",
        "unknown_version": f"v3.{approval_id}.{signature}",
        "no_version": f"{approval_id}.{signature}",
        "truncated": token[:-5],
        "extra_segment": f"{token}.x",
        "uppercase_id": f"{version}.{approval_id.upper()}.{signature}",
        "padded": f"{token}=",
        "whitespace": f" {token}",
        "non_canonical_base64": f"{version}.{approval_id}.{signature[:-1]}{same_bytes}",
        "empty": "",
        "too_long": token + "A" * 200,
    }


@pytest.mark.parametrize("variant", [
    "signature_first_char", "signature_last_char", "other_approval_id", "old_version_v1", "unknown_version",
    "no_version",
    "truncated", "extra_segment", "uppercase_id", "padded", "whitespace", "non_canonical_base64",
    "empty", "too_long",
])
def test_malformed_or_tampered_tokens_are_refused(approvals, validated, session_factory, variant, alice):
    issued = issue(approvals, validated, user_id=alice)
    other = issue(approvals, validated, user_id=alice)
    bad = token_variants(issued.token, other.approval_id)[variant]
    assert bad != issued.token

    with pytest.raises(InvalidApprovalError):
        approvals.consume(bad, user_id=alice)
    for approval_id in (issued.approval_id, other.approval_id):
        assert record(session_factory, approval_id).consumed_at is None
    approvals.consume(issued.token, user_id=alice)  # the genuine token still works


@pytest.mark.parametrize("token", [None, 123, b"v1.x.y", ["v1"]])
def test_non_string_tokens_are_refused(approvals, token, alice):
    with pytest.raises(InvalidApprovalError):
        approvals.consume(token, user_id=alice)


def test_unknown_approval_id_is_refused(approvals, alice):
    signature = aps._b64(secrets.token_bytes(32))
    with pytest.raises(InvalidApprovalError):
        approvals.consume(f"v2.{uuid.uuid4()}.{signature}", user_id=alice)


def test_token_signed_with_another_key_is_refused(approvals, validated, session_factory, monkeypatch, alice):
    issued = issue(approvals, validated, user_id=alice)
    monkeypatch.setattr(config, "QUERY_APPROVAL_SECRET", secrets.token_urlsafe(48))

    with pytest.raises(InvalidApprovalError):
        approvals.consume(issued.token, user_id=alice)
    assert record(session_factory, issued.approval_id).consumed_at is None


def test_signature_covers_every_field_canonically():
    key = secrets.token_bytes(32)
    base = dict(approval_id=uuid.uuid4(), user_id=uuid.uuid4(), nonce="n" * 43, sql="SELECT 1", row_limit=10,
                expires_at=datetime(2026, 12, 6, 12, 0, tzinfo=UTC), tables=("customers", "orders"))
    reference = sign_approval(key, **base)

    assert sign_approval(key, **base) == reference  # deterministic
    # Same instant in another timezone: same signature.
    other_tz = base | {"expires_at": base["expires_at"].astimezone(datetime.now().astimezone().tzinfo)}
    assert sign_approval(key, **other_tz) == reference
    for change in [
        {"approval_id": uuid.uuid4()}, {"user_id": uuid.uuid4()}, {"nonce": "m" * 43}, {"sql": "SELECT 2"}, {"sql": "SELECT 1 "},
        {"row_limit": 11}, {"expires_at": base["expires_at"] + timedelta(microseconds=1)},
        {"tables": ("orders", "customers")}, {"tables": ("customers",)},
    ]:
        assert sign_approval(key, **(base | change)) != reference, change
    assert sign_approval(secrets.token_bytes(32), **base) != reference
    with pytest.raises(ValueError):
        sign_approval(key, **(base | {"expires_at": datetime(2026, 12, 6)}))


# ------------------------------------------------------------ signing secret


BAD_SECRETS = [
    None,
    "",
    "   ",
    "short-secret-1234",
    "x" * 31,
    "change-me-" + "Q7v9Kp2LmN4rT8wZ3yH6jB1cF5dG0sXe",
    "your-approval-secret-" + "Q7v9Kp2LmN4rT8wZ3yH6",
    "PLACEHOLDER_" + "Q7v9Kp2LmN4rT8wZ3yH6jB1cF5dG",
    "replace-with-a-long-random-value-0123456789",
    "ab" * 32,
    "a" * 64,
]


@pytest.mark.parametrize("bad", BAD_SECRETS)
def test_missing_short_or_placeholder_secrets_fail_closed(session_factory, validated, monkeypatch, caplog, bad):
    monkeypatch.setattr(config, "QUERY_APPROVAL_SECRET", bad)
    approvals = ApprovalService(session_factory)

    with pytest.raises(ApprovalConfigError):
        approvals.ensure_configured()
    with pytest.raises(ApprovalConfigError):
        issue(approvals, validated, user_id=uuid.uuid4())
    with pytest.raises(ApprovalConfigError):
        approvals.consume(f"v2.{uuid.uuid4()}.{aps._b64(secrets.token_bytes(32))}", user_id=uuid.uuid4())

    with session_factory() as session:
        assert session.scalars(select(QueryApproval)).all() == []
    if bad and bad.strip():
        assert bad not in caplog.text


def test_generated_secret_is_accepted():
    key = secrets.token_urlsafe(48)  # the documented generation command
    assert load_signing_key(key) == key.encode()


# ------------------------------------------------------------ outcome and failures


def test_record_outcome_after_consumption(approvals, validated, session_factory, alice):
    ok, failed = issue(approvals, validated, user_id=alice), issue(approvals, validated, user_id=alice)
    approvals.consume(ok.token, user_id=alice)
    approvals.consume(failed.token, user_id=alice)

    approvals.record_outcome(ok.approval_id, user_id=alice, succeeded=True, row_count=7)
    approvals.record_outcome(failed.approval_id, user_id=alice, succeeded=False, error_code="timeout")

    good, bad = record(session_factory, ok.approval_id), record(session_factory, failed.approval_id)
    assert (good.status, good.row_count, good.error_code) == ("succeeded", 7, None)
    assert (bad.status, bad.error_code) == ("failed", "timeout")
    assert good.finished_at is not None and bad.finished_at is not None


def test_unreachable_store_is_reported_safely(approval_secret, validated, caplog):
    engine = create_engine("postgresql+psycopg://nobody:nopass@127.0.0.1:1/querymind_test",
                           connect_args={"connect_timeout": 2})
    try:
        approvals = ApprovalService(sessionmaker(bind=engine))
        with pytest.raises(ApprovalStoreError):
            issue(approvals, validated, user_id=uuid.uuid4())
        with pytest.raises(ApprovalStoreError):
            approvals.consume(f"v2.{uuid.uuid4()}.{aps._b64(secrets.token_bytes(32))}", user_id=uuid.uuid4())
    finally:
        engine.dispose()
    assert validated.sql not in caplog.text
    assert "nopass" not in caplog.text


def test_logs_never_contain_tokens_secrets_or_sql(approvals, validated, approval_secret, caplog, alice):
    caplog.set_level("DEBUG", logger="app")
    issued = issue(approvals, validated, user_id=alice)
    with pytest.raises(InvalidApprovalError):
        approvals.consume(issued.token[:-1] + _flip(issued.token[-1]), user_id=alice)
    approvals.consume(issued.token, user_id=alice)
    with pytest.raises(ApprovalAlreadyUsedError):
        approvals.consume(issued.token, user_id=alice)

    signature = issued.token.rsplit(".", 1)[1]
    assert caplog.records  # something was logged...
    for secret_text in (issued.token, signature, approval_secret, validated.sql, "Which customers?"):
        assert secret_text not in caplog.text  # ...but none of this


# ------------------------------------------------------------ ownership


def test_issue_records_the_owner(approvals, validated, session_factory, alice):
    issued = issue(approvals, validated, user_id=alice)
    assert record(session_factory, issued.approval_id).user_id == alice


@pytest.mark.parametrize("user_id", [None, str(uuid.uuid4()), 1])
def test_owner_must_be_a_uuid(approvals, validated, user_id):
    with pytest.raises(TypeError):
        approvals.issue(validated, user_id=user_id, question="q", explanation="e")
    with pytest.raises(TypeError):
        approvals.consume(f"v2.{uuid.uuid4()}.{aps._b64(secrets.token_bytes(32))}", user_id=user_id)


def test_another_user_cannot_consume_a_copied_token(approvals, validated, session_factory, alice, bob, caplog):
    issued = issue(approvals, validated, user_id=alice)

    with pytest.raises(InvalidApprovalError) as refused:
        approvals.consume(issued.token, user_id=bob)
    stored = record(session_factory, issued.approval_id)
    assert (stored.status, stored.consumed_at, stored.user_id) == ("pending", None, alice)

    # Same answer as for an approval that does not exist: no hint it is someone else's.
    with pytest.raises(InvalidApprovalError) as unknown:
        approvals.consume(f"v2.{uuid.uuid4()}.{aps._b64(secrets.token_bytes(32))}", user_id=bob)
    assert (refused.value.code, refused.value.message) == (unknown.value.code, unknown.value.message)

    approvals.consume(issued.token, user_id=alice)  # the owner still can
    assert issued.token not in caplog.text


def test_failed_ownership_check_does_not_lock_the_owners_row(approvals, validated, test_engine, alice, bob):
    """While the owner's row is locked elsewhere, another user's attempt returns
    at once: it never tried to lock (or wait for) that row."""
    issued = issue(approvals, validated, user_id=alice)
    outcome = {}

    with test_engine.connect() as holder:
        assert_test_database(holder)
        holder.execute(text("SELECT 1 FROM querymind_internal.query_approvals WHERE id = :id FOR UPDATE"),
                       {"id": issued.approval_id})

        def attempt():
            try:
                approvals.consume(issued.token, user_id=bob)
            except Exception as exc:  # noqa: BLE001 - reported below
                outcome["error"] = type(exc).__name__

        thread = threading.Thread(target=attempt)
        thread.start()
        thread.join(timeout=5)
        still_waiting = thread.is_alive()
        holder.rollback()
    thread.join(timeout=30)
    assert not still_waiting, "the other user's attempt waited for the owner's row lock"
    assert outcome == {"error": "InvalidApprovalError"}


def test_changing_the_stored_owner_invalidates_the_token(approvals, validated, session_factory, test_engine,
                                                        alice, bob):
    issued = issue(approvals, validated, user_id=alice)
    admin(test_engine, "UPDATE querymind_internal.query_approvals SET user_id = :b WHERE id = :id",
          b=bob, id=issued.approval_id)

    for user in (bob, alice):  # bob: signature mismatch; alice: no longer her row
        with pytest.raises(InvalidApprovalError):
            approvals.consume(issued.token, user_id=user)
    assert record(session_factory, issued.approval_id).consumed_at is None


def test_v1_token_for_a_real_approval_is_refused(approvals, validated, session_factory, alice):
    """An old-format token, correctly signed the old way, is not accepted."""
    issued = issue(approvals, validated, user_id=alice)
    stored = record(session_factory, issued.approval_id)
    import hashlib
    import hmac
    import json

    payload = {"domain": aps.SIGNING_DOMAIN, "version": "v1", "approval_id": str(stored.id), "nonce": stored.nonce,
               "sql_sha256": hashlib.sha256(stored.sql.encode()).hexdigest(), "row_limit": stored.row_limit,
               "expires_at_us": aps._epoch_microseconds(stored.expires_at), "tables": list(stored.tables)}
    message = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    v1 = f"v1.{stored.id}.{aps._b64(hmac.new(load_signing_key(config.QUERY_APPROVAL_SECRET), message, hashlib.sha256).digest())}"

    with pytest.raises(InvalidApprovalError):
        approvals.consume(v1, user_id=alice)
    assert record(session_factory, issued.approval_id).consumed_at is None


def test_record_outcome_only_for_the_owner(approvals, validated, session_factory, alice, bob):
    issued = issue(approvals, validated, user_id=alice)
    approvals.consume(issued.token, user_id=alice)
    approvals.record_outcome(issued.approval_id, user_id=bob, succeeded=True, row_count=1)
    assert record(session_factory, issued.approval_id).status == "executing"
    approvals.record_outcome(issued.approval_id, user_id=alice, succeeded=True, row_count=1)
    assert record(session_factory, issued.approval_id).status == "succeeded"


def test_concurrent_mixed_users_only_the_owner_wins_once(approvals, validated, alice, bob):
    issued = issue(approvals, validated, user_id=alice)
    users = [alice] * 4 + [bob] * 4
    barrier, outcomes, lock = threading.Barrier(len(users)), [], threading.Lock()

    def attempt(user):
        barrier.wait()
        try:
            approvals.consume(issued.token, user_id=user)
            result = "consumed"
        except ApprovalAlreadyUsedError:
            result = "already_used"
        except InvalidApprovalError:
            result = "invalid"
        except Exception as exc:  # noqa: BLE001 - reported below
            result = type(exc).__name__
        with lock:
            outcomes.append((user == alice, result))

    threads = [threading.Thread(target=attempt, args=(u,)) for u in users]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert sorted(r for owner, r in outcomes if owner) == ["already_used"] * 3 + ["consumed"]
    assert [r for owner, r in outcomes if not owner] == ["invalid"] * 4


# ------------------------------------------------------------ the table's guard trigger (any role)


def guarded(test_engine, sql, **params):
    """Run as the administrator WITH the trigger active; returns the SQLSTATE or None."""
    from sqlalchemy.exc import DBAPIError

    try:
        with test_engine.begin() as conn:
            assert_test_database(conn)
            conn.execute(text(sql), params)
    except DBAPIError as exc:
        return getattr(exc.orig, "sqlstate", None)
    return None


APPROVALS = "querymind_internal.query_approvals"
CHECK_VIOLATION = "23514"


@pytest.mark.parametrize("statement", [
    f"UPDATE {APPROVALS} SET consumed_at = NULL, status = 'pending' WHERE id = :id",
    f"UPDATE {APPROVALS} SET consumed_at = consumed_at + interval '1 second' WHERE id = :id",
    f"UPDATE {APPROVALS} SET status = 'pending', consumed_at = NULL WHERE id = :id",
    f"UPDATE {APPROVALS} SET sql = sql || ' ' WHERE id = :id",
    f"UPDATE {APPROVALS} SET expires_at = expires_at + interval '1 hour' WHERE id = :id",
    f"UPDATE {APPROVALS} SET user_id = :other WHERE id = :id",
    f"UPDATE {APPROVALS} SET row_limit = 11 WHERE id = :id",
])
def test_trigger_refuses_resetting_or_changing_a_consumed_approval(approvals, validated, test_engine, alice, bob,
                                                                    statement):
    issued = issue(approvals, validated, user_id=alice)
    approvals.consume(issued.token, user_id=alice)
    params = {"id": issued.approval_id}
    if ":other" in statement:
        params["other"] = bob
    assert guarded(test_engine, statement, **params) == CHECK_VIOLATION


@pytest.mark.parametrize(("start", "statement", "allowed"), [
    ("pending", "SET status = 'succeeded', consumed_at = now()", False),
    ("pending", "SET status = 'executing', consumed_at = now()", True),
    ("executing", "SET status = 'pending', consumed_at = NULL", False),
    ("executing", "SET status = 'succeeded', finished_at = now()", True),
    ("executing", "SET status = 'failed', error_code = 'x'", True),
    ("succeeded", "SET status = 'failed'", False),
    ("succeeded", "SET row_count = 999", False),
    ("failed", "SET status = 'executing'", False),
])
def test_trigger_allows_only_forward_status_transitions(approvals, validated, test_engine, alice, start, statement,
                                                        allowed):
    issued = issue(approvals, validated, user_id=alice)
    if start != "pending":
        approvals.consume(issued.token, user_id=alice)
    if start in ("succeeded", "failed"):
        approvals.record_outcome(issued.approval_id, user_id=alice, succeeded=start == "succeeded")
    result = guarded(test_engine, f"UPDATE {APPROVALS} {statement} WHERE id = :id", id=issued.approval_id)
    assert result == (None if allowed else CHECK_VIOLATION)


def test_owner_cannot_be_deleted_while_it_has_approvals(approvals, validated, test_engine, alice):
    issue(approvals, validated, user_id=alice)
    assert guarded(test_engine, "DELETE FROM querymind_internal.users WHERE id = :id", id=alice) == "23001"
