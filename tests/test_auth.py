"""Authentication: Argon2id passwords, settings, operator accounts, sessions,
CSRF/Origin/Host checks, login throttling, cookies and logging.

Database tests run on querymind_test as the test administrator (the same
service code runs as the real runtime role in test_app_role.py).
"""

import hashlib
import io
import secrets
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.auth import accounts, manage, passwords
from app.auth.service import AuthService, decode_session_token
from app.auth.web import get_auth_settings
from app.core import config
from app.core.config import AuthConfigError
from app.main import app
from tests.conftest import TEST_ORIGIN, TEST_PASSWORD, assert_test_database, browser_client, insert_user

ALICE = "alice@example.com"
COOKIE = config.SECURE_SESSION_COOKIE


def admin(session_factory, sql, **params):
    with session_factory() as session, session.begin():
        assert_test_database(session.connection())
        return session.execute(text(sql), params)


def scalar(session_factory, sql, **params):
    with session_factory() as session:
        return session.execute(text(sql), params).scalar()


def error_of(response):
    return response.json()["error"]["code"]


@pytest.fixture
def db(auth_on_test_database):
    return auth_on_test_database


@pytest.fixture
def alice(db):
    return insert_user(db, ALICE, display_name="Alice")


@pytest.fixture
def client(db):
    with browser_client(app) as test_client:
        yield test_client


@pytest.fixture
def signed_in(client, alice):
    response = client.login(ALICE)
    assert response.status_code == 200, response.text
    return client


def cookie_headers(response):
    return [h for h in response.headers.get_list("set-cookie")]


# ------------------------------------------------------------ passwords


def test_hashes_are_argon2id_with_pinned_parameters():
    hashed = passwords.hash_password(TEST_PASSWORD)
    assert hashed.startswith("$argon2id$v=19$m=65536,t=3,p=4$")
    assert TEST_PASSWORD not in hashed
    assert passwords.verify_password(hashed, TEST_PASSWORD) is True
    assert passwords.verify_password(hashed, TEST_PASSWORD + " ") is False
    assert passwords.hash_password(TEST_PASSWORD) != hashed  # salted
    assert passwords.needs_rehash(hashed) is False


@pytest.mark.parametrize("bad_hash", ["", "plaintext", "$argon2id$", "$2b$12$abcdefghijklmnopqrstuv", None])
def test_malformed_hashes_never_verify(bad_hash):
    assert passwords.verify_password(bad_hash, TEST_PASSWORD) is False


def test_weaker_parameters_need_rehash():
    from argon2 import PasswordHasher, Type

    weak = PasswordHasher(time_cost=1, memory_cost=8 * 1024, parallelism=1, type=Type.ID).hash(TEST_PASSWORD)
    assert passwords.verify_password(weak, TEST_PASSWORD) is True  # still accepted...
    assert passwords.needs_rehash(weak) is True  # ...and reported for the operator to upgrade


@pytest.mark.parametrize(("password", "ok"), [
    ("a" * 14, False), ("a" * 15, True), ("all lower case words", True), ("x" * 256, True), ("x" * 257, False),
    ("😀" * 15, True), ("fifteen chars\x00!", False), (None, False), (123456789012345, False),
])
def test_password_policy_is_length_only(password, ok):
    if ok:
        assert passwords.check_password_policy(password) == password
    else:
        with pytest.raises(passwords.PasswordPolicyError) as info:
            passwords.check_password_policy(password)
        if isinstance(password, str):
            assert password not in str(info.value)


# ------------------------------------------------------------ settings


@pytest.mark.parametrize(("raw", "origin", "host"), [
    ("https://QueryMind.Example.com", "https://querymind.example.com", "querymind.example.com"),
    ("https://q.example.com:443", "https://q.example.com", "q.example.com"),
    ("https://q.example.com:8443", "https://q.example.com:8443", "q.example.com:8443"),
    ("http://127.0.0.1:8000", "http://127.0.0.1:8000", "127.0.0.1:8000"),
    ("http://[::1]:8000", "http://[::1]:8000", "[::1]:8000"),
])
def test_public_origin_is_normalised(raw, origin, host):
    assert config.parse_public_origin(raw) == (origin, host)


@pytest.mark.parametrize("raw", [
    "querymind.example.com", "https://q.example.com/", "https://q.example.com/ui", "https://q.example.com?x=1",
    "https://user:pw@q.example.com", "ftp://q.example.com", "https://", "https://q.example.com:99999",
    "https://q.exämple.com", "https://q.example.com#x", "https:// q.example.com",
])
def test_invalid_public_origins_are_refused_without_echoing(raw):
    with pytest.raises(AuthConfigError) as info:
        config.parse_public_origin(raw)
    assert info.value.missing is False
    with pytest.raises(AuthConfigError) as other:
        config.parse_public_origin("https://other.example/path")
    assert str(info.value) == str(other.value)  # fixed text: the value is never echoed


@pytest.mark.parametrize(("env", "message"), [
    ({"QUERYMIND_PUBLIC_ORIGIN": "http://querymind.example.com", "SESSION_COOKIE_SECURE": "false"}, "only with a local"),
    ({"QUERYMIND_PUBLIC_ORIGIN": "http://127.0.0.1:8000"}, "plain http"),
    ({"QUERYMIND_PUBLIC_ORIGIN": "http://querymind.example.com"}, "plain http"),
    ({"SESSION_COOKIE_SECURE": "false"}, "only with a local"),
    ({"SESSION_COOKIE_SECURE": "maybe"}, "true or false"),
    ({"SESSION_IDLE_MINUTES": "4"}, "SESSION_IDLE_MINUTES"),
    ({"SESSION_ABSOLUTE_HOURS": "25"}, "SESSION_ABSOLUTE_HOURS"),
    ({"SESSION_IDLE_MINUTES": "120", "SESSION_ABSOLUTE_HOURS": "1"}, "must not exceed"),
    ({"QUERYMIND_AUTH_SECRET": "too-short-secret"}, "shorter than"),
    ({"QUERYMIND_AUTH_SECRET": "change-me-" + "Q7v9Kp2LmN4rT8wZ3yH6jB1cF5dG0sXe"}, "placeholder"),
    ({"QUERYMIND_AUTH_SECRET": "ab" * 32}, "distinct"),
])
def test_invalid_auth_settings_are_refused(monkeypatch, env, message):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(AuthConfigError, match=message) as info:
        config.load_auth_settings()
    assert info.value.missing is False
    secret = env.get("QUERYMIND_AUTH_SECRET")
    if secret:
        assert secret not in str(info.value)


def test_auth_secret_must_differ_from_the_approval_secret(monkeypatch):
    shared = secrets.token_urlsafe(48)
    monkeypatch.setenv("QUERYMIND_AUTH_SECRET", shared)
    monkeypatch.setenv("QUERY_APPROVAL_SECRET", shared)
    with pytest.raises(AuthConfigError, match="must differ"):
        config.load_auth_settings()


@pytest.mark.parametrize("name", ["QUERYMIND_PUBLIC_ORIGIN", "QUERYMIND_AUTH_SECRET"])
def test_missing_settings_are_reported_as_missing(monkeypatch, name):
    monkeypatch.delenv(name)
    with pytest.raises(AuthConfigError, match=name) as info:
        config.load_auth_settings()
    assert info.value.missing is True


def test_settings_defaults_and_secret_is_never_shown():
    settings = config.load_auth_settings()
    assert (settings.public_origin, settings.cookie_secure, settings.cookie_name) == (TEST_ORIGIN, True, COOKIE)
    assert settings.idle_timeout == timedelta(minutes=30)
    assert settings.absolute_lifetime == timedelta(hours=8)
    assert settings.secret.decode() not in repr(settings) and settings.secret.decode() not in str(settings)


def test_local_development_settings(monkeypatch):
    monkeypatch.setenv("QUERYMIND_PUBLIC_ORIGIN", "http://localhost:8000")
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")
    settings = config.load_auth_settings()
    assert (settings.cookie_secure, settings.cookie_name, settings.https) == (False, "qm_session", False)


def test_invalid_settings_stop_startup(monkeypatch):
    monkeypatch.setenv("SESSION_IDLE_MINUTES", "1")
    get_auth_settings.cache_clear()
    with pytest.raises(RuntimeError, match="SESSION_IDLE_MINUTES"):
        with TestClient(app, base_url=TEST_ORIGIN):
            pass


def test_missing_settings_disable_sign_in_but_not_the_process(monkeypatch, caplog):
    monkeypatch.delenv("QUERYMIND_AUTH_SECRET")
    get_auth_settings.cache_clear()
    with browser_client(app) as client:
        assert client.get("/health/live").json() == {"status": "ok"}
        response = client.post("/auth/login", json={"email": ALICE, "password": TEST_PASSWORD})
        assert (response.status_code, error_of(response)) == (503, "auth_not_configured")
        assert client.get("/ui", follow_redirects=False).headers["location"] == "/login"
        assert client.get("/auth/session").status_code == 503
    assert "QUERYMIND_AUTH_SECRET" in caplog.text


def test_unsafe_requests_are_refused_while_unconfigured(monkeypatch):
    monkeypatch.delenv("QUERYMIND_PUBLIC_ORIGIN")
    get_auth_settings.cache_clear()
    with TestClient(app, base_url=TEST_ORIGIN) as client:
        response = client.post("/queries/executions", json={"approval_token": "x"}, headers={"Origin": TEST_ORIGIN})
    assert (response.status_code, error_of(response)) == (503, "auth_not_configured")


# ------------------------------------------------------------ operator accounts


@pytest.mark.parametrize(("raw", "expected"), [
    ("  Alice@Example.COM ", "alice@example.com"), ("a@b", "a@b"), ("first.last+tag@sub.example.org", None),
])
def test_emails_are_normalised(raw, expected):
    assert accounts.normalise_email(raw) == (expected or raw)


@pytest.mark.parametrize("raw", ["", "no-at-sign", "two@@example.com", "a@b@c", "spa ce@example.com",
                                 "ünicode@example.com", "x" * 250 + "@ex.com", "@example.com", "alice@", None])
def test_invalid_emails_are_refused(raw):
    with pytest.raises(accounts.AccountError):
        accounts.normalise_email(raw)


def test_create_user_stores_only_an_argon2id_hash(db):
    account = accounts.create_user(db, " Alice@Example.com ", TEST_PASSWORD, "Alice")
    assert (account.email, account.display_name, account.is_active) == (ALICE, "Alice", True)
    stored = scalar(db, "SELECT password_hash FROM querymind_internal.users WHERE id = :id", id=account.id)
    assert stored.startswith("$argon2id$") and TEST_PASSWORD not in stored
    everything = scalar(db, "SELECT string_agg(u::text, '') FROM querymind_internal.users u")
    assert TEST_PASSWORD not in everything
    with pytest.raises(accounts.AccountError, match="already exists"):
        accounts.create_user(db, "ALICE@example.com", TEST_PASSWORD)
    with pytest.raises(passwords.PasswordPolicyError):
        accounts.create_user(db, "bob@example.com", "short")


def test_database_refuses_unnormalised_emails_and_non_argon2id_hashes(db):
    from sqlalchemy.exc import IntegrityError

    for email, hashed in (("Alice@example.com", "$argon2id$x"), ("bob@example.com", "$2b$12$bcrypt"),
                          ("not an email", "$argon2id$x")):
        with pytest.raises(IntegrityError):
            admin(db, "INSERT INTO querymind_internal.users (id, email, password_hash) VALUES (:i, :e, :h)",
                  i=uuid.uuid4(), e=email, h=hashed)


def test_cli_creates_users_without_printing_secrets(db, capsys):
    code = manage.main(["create-user", ALICE, "--display-name", "Alice"], session_factory=db,
                       read_password=lambda twice, stdin: TEST_PASSWORD)
    out = capsys.readouterr()
    assert code == 0 and "Created account alice@example.com" in out.out
    stored = scalar(db, "SELECT password_hash FROM querymind_internal.users")
    for text_ in (out.out, out.err):
        assert TEST_PASSWORD not in text_ and stored not in text_ and "argon2" not in text_

    assert manage.main(["create-user", ALICE], session_factory=db,
                       read_password=lambda t, s: TEST_PASSWORD) == 1
    assert manage.main(["create-user", "bob@example.com"], session_factory=db,
                       read_password=lambda t, s: "short") == 1
    assert "15-256 characters" not in capsys.readouterr().out


def test_cli_reads_a_password_from_stdin_or_getpass(monkeypatch):
    assert manage._read_password(True, True, io.StringIO(TEST_PASSWORD + "\n")) == TEST_PASSWORD
    answers = iter([TEST_PASSWORD, TEST_PASSWORD + "x"])
    monkeypatch.setattr(manage.getpass, "getpass", lambda prompt: next(answers))
    with pytest.raises(passwords.PasswordPolicyError, match="did not match"):
        manage._read_password(True, False)


def test_cli_has_no_registration_or_password_argument():
    parser = manage._parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["create-user", ALICE, "--password", TEST_PASSWORD])
    with pytest.raises(SystemExit):
        parser.parse_args(["register", ALICE])


# ------------------------------------------------------------ sign-in


def test_login_sets_a_hardened_cookie_and_returns_no_secrets(client, alice, db):
    response = client.login(ALICE)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"user", "csrf_token", "expires_at", "idle_expires_at"}
    assert body["user"] == {"id": str(alice), "email": ALICE, "display_name": "Alice"}
    assert response.headers["cache-control"] == "no-store"

    [cookie] = cookie_headers(response)
    name, _, rest = cookie.partition("=")
    token = rest.split(";", 1)[0]
    attributes = {part.strip().split("=", 1)[0].lower(): part.strip() for part in cookie.split(";")[1:]}
    assert name == COOKIE == "__Host-qm_session"
    assert {"httponly", "secure", "samesite", "path", "max-age"} <= set(attributes)
    assert attributes["samesite"].lower() == "samesite=strict"
    assert attributes["path"] == "Path=/" and attributes["max-age"] == "Max-Age=28800"
    assert "domain" not in attributes and "expires" in attributes or "max-age" in attributes
    assert token not in response.text and body["csrf_token"] != token

    raw = decode_session_token(token)
    assert raw is not None and len(raw) == 32
    hashes = admin(db, "SELECT token_hash FROM querymind_internal.user_sessions").scalars().all()
    assert hashes == [hashlib.sha256(raw).digest()]  # only the hash is stored
    dump = scalar(db, "SELECT string_agg(s::text, '') FROM querymind_internal.user_sessions s")
    assert token not in dump and raw.hex() not in dump


def test_login_is_case_insensitive_for_the_email(client, alice):
    assert client.login("  ALICE@Example.com ").status_code == 200


@pytest.mark.parametrize("case", ["unknown", "wrong_password", "disabled", "malformed_email", "empty_password_like"])
def test_failed_logins_all_look_the_same(client, db, alice, case, monkeypatch):
    dummy_calls = []
    real = passwords.verify_against_dummy
    monkeypatch.setattr("app.auth.service.verify_against_dummy", lambda p: (dummy_calls.append(1), real(p)))
    if case == "disabled":
        accounts.set_active(db, ALICE, False)
    email, password = {
        "unknown": ("nobody@example.com", TEST_PASSWORD),
        "wrong_password": (ALICE, TEST_PASSWORD + "!"),
        "disabled": (ALICE, TEST_PASSWORD),
        "malformed_email": ("not an email", TEST_PASSWORD),
        "empty_password_like": (ALICE, " "),
    }[case]
    response = client.post("/auth/login", json={"email": email, "password": password})
    assert response.status_code == 401
    assert response.json() == {"error": {"code": "invalid_credentials",
                                         "message": "The email or password is incorrect."}}
    assert cookie_headers(response) == []
    # Unknown and disabled accounts still spend a full Argon2id verification.
    assert len(dummy_calls) == (1 if case in ("unknown", "disabled", "malformed_email") else 0)


@pytest.mark.parametrize("body", [
    {"email": ALICE}, {"password": TEST_PASSWORD}, {"email": ALICE, "password": TEST_PASSWORD, "remember": True},
    {"email": ALICE, "password": "x" * 1025}, {"email": ALICE, "password": 123},
])
def test_login_request_is_strict_and_never_echoes_the_password(client, alice, body):
    response = client.post("/auth/login", json=body)
    assert (response.status_code, error_of(response)) == (422, "invalid_request")
    assert TEST_PASSWORD not in response.text and "x" * 50 not in response.text


def test_there_is_no_registration_endpoint(client):
    for path in ("/auth/register", "/auth/signup", "/register", "/users"):
        assert client.post(path, json={"email": "new@example.com", "password": TEST_PASSWORD}).status_code in (404, 405)


# ------------------------------------------------------------ sessions


def test_current_session_and_csrf_token(signed_in):
    response = signed_in.get("/auth/session")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json()["user"]["email"] == ALICE
    assert response.json()["csrf_token"] == signed_in.csrf_token


def test_no_cookie_is_not_authenticated(client):
    response = client.get("/auth/session")
    assert (response.status_code, error_of(response)) == (401, "not_authenticated")


@pytest.mark.parametrize("value", ["A" * 43, "not-a-token", "A" * 42 + "B", secrets.token_urlsafe(32) + "=="])
def test_unknown_or_malformed_cookie_is_expired_and_cleared(client, value):
    client.cookies.set(COOKIE, value)
    response = client.get("/auth/session")
    assert (response.status_code, error_of(response)) == (401, "session_expired")
    [cleared] = cookie_headers(response)
    assert cleared.startswith(f"{COOKIE}=") and "Max-Age=0" in cleared


def session_token(client):
    return client.cookies.get(COOKIE)


@pytest.mark.parametrize(("change", "expired"), [
    ("last_seen_at = clock_timestamp() - interval '29 minutes'", False),
    ("last_seen_at = clock_timestamp() - interval '31 minutes'", True),
    ("expires_at = created_at + interval '1 microsecond'", True),  # absolute lifetime over
    ("revoked_at = clock_timestamp()", True),
])
def test_idle_and_absolute_expiry_use_the_database_clock(signed_in, db, change, expired):
    admin(db, f"UPDATE querymind_internal.user_sessions SET {change}")
    response = signed_in.get("/auth/session")
    assert response.status_code == (401 if expired else 200)


def test_idle_timer_is_refreshed_at_most_once_a_minute(signed_in, db):
    def last_seen():
        return scalar(db, "SELECT last_seen_at FROM querymind_internal.user_sessions")

    first = last_seen()
    signed_in.get("/auth/session")
    assert last_seen() == first  # less than a minute: no write
    admin(db, "UPDATE querymind_internal.user_sessions SET last_seen_at = last_seen_at - interval '2 minutes'")
    before = last_seen()
    signed_in.get("/auth/session")
    assert last_seen() > before


def test_absolute_lifetime_is_eight_hours(signed_in, db):
    lifetime = scalar(db, "SELECT expires_at - last_seen_at FROM querymind_internal.user_sessions")
    assert timedelta(hours=8) - timedelta(seconds=1) < lifetime <= timedelta(hours=8)


def test_login_rotates_the_session(signed_in, db):
    old_token = session_token(signed_in)
    assert signed_in.login(ALICE).status_code == 200
    new_token = session_token(signed_in)
    assert new_token != old_token
    assert scalar(db, "SELECT count(*) FROM querymind_internal.user_sessions WHERE revoked_at IS NULL") == 1
    with browser_client(app) as stale:
        stale.cookies.set(COOKIE, old_token)
        assert error_of(stale.get("/auth/session")) == "session_expired"


def test_logout_needs_the_csrf_token_then_revokes_and_clears(signed_in, db):
    token = session_token(signed_in)
    refused = signed_in.post("/auth/logout", headers={"X-CSRF-Token": "wrong"})
    assert (refused.status_code, error_of(refused)) == (403, "csrf_failed")
    assert signed_in.get("/auth/session").status_code == 200  # still signed in

    response = signed_in.post("/auth/logout")
    assert response.status_code == 204
    assert any(c.startswith(f"{COOKIE}=") and "Max-Age=0" in c for c in cookie_headers(response))
    assert scalar(db, "SELECT revoked_at IS NOT NULL FROM querymind_internal.user_sessions") is True
    with browser_client(app) as replay:
        replay.cookies.set(COOKIE, token)
        assert error_of(replay.get("/auth/session")) == "session_expired"
        assert replay.post("/auth/logout").status_code == 204  # idempotent, no session needed


def test_logout_from_another_site_is_refused(signed_in):
    response = signed_in.post("/auth/logout", headers={"Origin": "https://evil.example"})
    assert (response.status_code, error_of(response)) == (403, "origin_not_allowed")
    assert signed_in.get("/auth/session").status_code == 200


@pytest.mark.parametrize("operation", ["set_password", "disable", "revoke_sessions"])
def test_operator_changes_end_existing_sessions(signed_in, db, operation):
    new_password = "a brand new long password"
    revoked = {
        "set_password": lambda: accounts.set_password(db, ALICE, new_password),
        "disable": lambda: accounts.set_active(db, ALICE, False),
        "revoke_sessions": lambda: accounts.revoke_sessions(db, ALICE),
    }[operation]()
    assert revoked == 1
    assert error_of(signed_in.get("/auth/session")) == "session_expired"
    if operation == "set_password":
        assert signed_in.login(ALICE, TEST_PASSWORD).status_code == 401
        assert signed_in.login(ALICE, new_password).status_code == 200


def test_password_change_invalidates_sessions_even_if_not_revoked(signed_in, db):
    """Defence in depth: a session older than the last password change is dead."""
    admin(db, "UPDATE querymind_internal.users SET password_changed_at = clock_timestamp()")
    assert error_of(signed_in.get("/auth/session")) == "session_expired"


def test_purge_removes_only_old_sessions_and_counters(signed_in, db):
    def add_session(label, created, expires, revoked="NULL"):
        admin(db, "INSERT INTO querymind_internal.user_sessions (id, user_id, token_hash, created_at, last_seen_at,"
                  f" expires_at, revoked_at) SELECT gen_random_uuid(), id, sha256(convert_to(:l, 'UTF8')),"
                  f" now() - interval '{created}', now() - interval '{created}', now() - interval '{expires}',"
                  f" {revoked} FROM querymind_internal.users", l=label)

    add_session("expired 8 days ago", "9 days", "8 days")                                   # deleted
    add_session("expired 6 days ago", "7 days", "6 days")                                   # kept
    add_session("revoked 8 days ago", "9 days", "-1 hour", "now() - interval '8 days'")    # deleted
    add_session("revoked 6 days ago", "7 days", "-1 hour", "now() - interval '6 days'")    # kept
    for label, age in (("old", "2 days"), ("recent", "12 hours")):
        admin(db, "INSERT INTO querymind_internal.login_throttle (key_hash, window_start, attempts)"
                  f" VALUES (sha256(convert_to(:l, 'UTF8')), now() - interval '{age}', 5)", l=label)

    assert accounts.purge_expired(db) == (2, 1)
    assert scalar(db, "SELECT count(*) FROM querymind_internal.user_sessions") == 3  # 2 kept + the live one
    windows = admin(db, "SELECT now() - window_start > interval '1 day' FROM querymind_internal.login_throttle"
                        " WHERE attempts = 5").scalars().all()
    assert windows == [False]  # the 2-day-old counter is gone, the 12-hour-old one kept
    assert scalar(db, "SELECT count(*) FROM querymind_internal.users") == 1
    assert signed_in.get("/auth/session").status_code == 200  # live session untouched
    assert accounts.purge_expired(db) == (0, 0)  # idempotent


# ------------------------------------------------------------ throttling


def attempt(client, email, password="definitely the wrong one"):
    return client.post("/auth/login", json={"email": email, "password": password})


def test_account_is_throttled_after_five_failures_even_for_the_right_password(client, alice, db):
    for _ in range(5):
        assert attempt(client, ALICE).status_code == 401
    blocked = client.login(ALICE)
    assert (blocked.status_code, error_of(blocked)) == (429, "too_many_attempts")
    assert cookie_headers(blocked) == []
    # Another account from the same address is unaffected.
    insert_user(db, "bob@example.com")
    assert client.login("bob@example.com").status_code == 200
    # Once the window is over, the account can sign in again.
    admin(db, "UPDATE querymind_internal.login_throttle SET window_start = clock_timestamp() - interval '16 minutes'")
    assert client.login(ALICE).status_code == 200


def test_unknown_accounts_are_throttled_the_same_way(client):
    for _ in range(5):
        assert attempt(client, "nobody@example.com").status_code == 401
    assert attempt(client, "nobody@example.com").status_code == 429


def test_success_resets_the_account_counter(client, alice):
    for _ in range(4):
        attempt(client, ALICE)
    assert client.login(ALICE).status_code == 200
    for _ in range(5):
        assert attempt(client, ALICE).status_code == 401


def test_address_is_throttled_across_accounts(client, alice):
    for i in range(30):
        assert attempt(client, f"user{i}@example.com").status_code == 401
    blocked = client.login(ALICE)
    assert (blocked.status_code, error_of(blocked)) == (429, "too_many_attempts")


def test_throttle_stores_no_email_or_address(client, db):
    attempt(client, "secret-person@example.com")
    rows = admin(db, "SELECT key_hash, attempts FROM querymind_internal.login_throttle").all()
    assert len(rows) == 2 and all(len(key) == 32 and attempts == 1 for key, attempts in rows)
    dump = scalar(db, "SELECT string_agg(t::text, '') FROM querymind_internal.login_throttle t")
    assert "secret-person" not in dump and "testclient" not in dump


# ------------------------------------------------------------ Origin, Host and headers


def raw_post(client, path, headers, json_body):
    import json

    return TestClient.request(client, "POST", path, content=json.dumps(json_body),
                              headers={"Content-Type": "application/json", **headers})


@pytest.mark.parametrize("headers", [
    {}, {"Origin": "https://evil.example"}, {"Origin": "null"}, {"Origin": "http://testserver"},
    {"Origin": TEST_ORIGIN, "Sec-Fetch-Site": "cross-site"}, {"Origin": TEST_ORIGIN, "Sec-Fetch-Site": "same-site"},
])
def test_login_requires_the_configured_origin(client, alice, db, headers):
    response = raw_post(client, "/auth/login", headers, {"email": ALICE, "password": TEST_PASSWORD})
    assert (response.status_code, error_of(response)) == (403, "origin_not_allowed")
    assert cookie_headers(response) == []
    assert scalar(db, "SELECT count(*) FROM querymind_internal.login_throttle") == 0  # refused before anything


def test_same_origin_fetch_metadata_is_accepted(client, alice):
    response = raw_post(client, "/auth/login", {"Origin": TEST_ORIGIN, "Sec-Fetch-Site": "same-origin"},
                        {"email": ALICE, "password": TEST_PASSWORD})
    assert response.status_code == 200


def test_other_host_headers_are_refused_except_for_liveness(client):
    response = client.get("/auth/session", headers={"Host": "evil.example"})
    assert (response.status_code, error_of(response)) == (400, "invalid_host")
    assert client.get("/health/live", headers={"Host": "10.0.0.5:8000"}).json() == {"status": "ok"}


def test_security_headers_on_api_responses(client):
    response = client.get("/auth/session")
    headers = response.headers
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert headers["content-security-policy"].startswith("default-src 'none'")
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["cache-control"] == "no-store"
    assert headers["strict-transport-security"] == "max-age=63072000"


def test_health_liveness_is_public_and_readiness_is_not(client):
    live = client.get("/health/live")
    assert live.json() == {"status": "ok"} and set(live.json()) == {"status"}
    ready = client.get("/health/database")
    assert (ready.status_code, error_of(ready)) == (401, "not_authenticated")
    assert "database" not in ready.text.lower()


def test_local_http_development_mode(monkeypatch, db, alice):
    monkeypatch.setenv("QUERYMIND_PUBLIC_ORIGIN", "http://127.0.0.1:8000")
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")
    get_auth_settings.cache_clear()
    with browser_client(app, origin="http://127.0.0.1:8000") as local:
        response = local.login(ALICE)
        assert response.status_code == 200
        [cookie] = cookie_headers(response)
        assert cookie.startswith("qm_session=") and "Secure" not in cookie
        assert "HttpOnly" in cookie and "SameSite=strict" in cookie
        assert "strict-transport-security" not in response.headers
        assert local.get("/auth/session").status_code == 200


# ------------------------------------------------------------ logging


def test_logs_never_contain_passwords_tokens_or_emails(client, alice, db, caplog):
    caplog.set_level("DEBUG")
    attempt(client, ALICE)
    attempt(client, "nobody@example.com")
    response = client.login(ALICE)
    token = session_token(client)
    client.get("/auth/session")
    client.post("/auth/logout", headers={"X-CSRF-Token": "wrong"})
    client.post("/auth/logout")
    assert caplog.records
    for secret in (TEST_PASSWORD, "definitely the wrong one", token, response.json()["csrf_token"], ALICE,
                   "nobody@example.com", get_auth_settings().secret.decode()):
        assert secret not in caplog.text


def test_auth_service_refuses_to_run_without_a_secret(db):
    from dataclasses import replace

    from app.auth.service import AuthNotConfiguredError

    with pytest.raises(AuthNotConfiguredError):
        AuthService(db, replace(get_auth_settings(), secret=b""))
