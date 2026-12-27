import os
from urllib.parse import quote

from dotenv import load_dotenv
from sqlalchemy.engine import URL

load_dotenv()


# --------------------------------------------------------------------------
# Database roles (scripts/owner_role.sql, app_role.sql, readonly_role.sql)
# --------------------------------------------------------------------------
# QueryMind uses three PostgreSQL login roles, each with its own credentials:
#
#   APP_DB_USER    runtime role (querymind_app): the FastAPI app's only
#                  connection. Approval records only; no application data.
#   OWNER_DB_USER  owner role (querymind_owner): owns the schemas and tables.
#                  Alembic and administrative commands (seeding) only; never
#                  used to serve requests, and never a fallback for the app.
#   QUERY_DB_USER  read-only role (querymind_readonly): runs approved queries.
#
# DB_USER / DB_PASSWORD are the PostgreSQL administrator (the Compose
# container's POSTGRES_USER). The application never connects with them; the
# test suite uses them to administer the isolated querymind_test database.
# DB_HOST, DB_PORT and DB_NAME are shared by every role.


class DatabaseConfigError(ValueError):
    """A database setting is missing or invalid. Messages name the settings
    involved and never contain their values."""


# Setting names per role: (user, password).
ROLE_SETTINGS = {
    "app": ("APP_DB_USER", "APP_DB_PASSWORD"),
    "owner": ("OWNER_DB_USER", "OWNER_DB_PASSWORD"),
    "query": ("QUERY_DB_USER", "QUERY_DB_PASSWORD"),
    "admin": ("DB_USER", "DB_PASSWORD"),
}


def _setting(name: str) -> str | None:
    """An environment value, or None if unset or blank. Not stripped: a
    password may legitimately start or end with spaces."""
    value = os.getenv(name)
    return value if value is not None and value.strip() else None


def parse_port(raw: str | int, *, name: str = "DB_PORT") -> int:
    text = str(raw).strip()
    if not (text.isascii() and text.isdigit()) or not 1 <= int(text) <= 65535:
        raise DatabaseConfigError(f"{name} must be a port number from 1 to 65535.")
    return int(text)


def build_database_url(
    *,
    user: str | None,
    password: str | None,
    host: str | None,
    port: str | int | None,
    database: str | None,
    user_setting: str,
    password_setting: str,
) -> URL:
    """A PostgreSQL URL from separate settings. Every part is required.

    URL.create escapes the credentials, so any password characters are safe
    (@ : / % # and spaces). Errors list the missing settings, never values.
    """
    provided = {
        user_setting: user,
        password_setting: password,
        "DB_HOST": host,
        "DB_PORT": port,
        "DB_NAME": database,
    }
    missing = [name for name, value in provided.items() if value is None or not str(value).strip()]
    if missing:
        raise DatabaseConfigError(f"Database configuration is incomplete: set {', '.join(missing)}.")
    return URL.create(
        "postgresql+psycopg",
        username=user,
        password=password,
        host=host,
        port=parse_port(port),
        database=database,
    )


def role_name(role: str) -> str | None:
    """The configured user name for a role ("app", "owner", "query", "admin")."""
    return _setting(ROLE_SETTINGS[role][0])


def _role_database_url(role: str, *, must_differ_from: tuple[str, ...]) -> URL:
    user_setting, password_setting = ROLE_SETTINGS[role]
    url = build_database_url(
        user=_setting(user_setting),
        password=_setting(password_setting),
        host=_setting("DB_HOST"),
        port=_setting("DB_PORT"),
        database=_setting("DB_NAME"),
        user_setting=user_setting,
        password_setting=password_setting,
    )
    for other in must_differ_from:
        if role_name(other) == url.username:
            raise DatabaseConfigError(
                f"{user_setting} must be a separate role from {ROLE_SETTINGS[other][0]}."
            )
    return url


def runtime_database_url() -> URL:
    """The FastAPI app's connection (querymind_app). Never falls back to the
    owner or administrator credentials."""
    return _role_database_url("app", must_differ_from=("admin", "owner", "query"))


def owner_database_url() -> URL:
    """The owner connection, for Alembic and administrative commands only."""
    return _role_database_url("owner", must_differ_from=("app", "query"))


def privileged_role_names() -> frozenset[str]:
    """Configured roles that must never run model-generated SQL."""
    return frozenset(name for name in (role_name("app"), role_name("owner"), role_name("admin")) if name)


# Gemini Developer API. A missing key is not an error here: it is reported
# only when the Gemini provider is actually used, so imports and the database
# health check keep working without it.
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash"
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or None
GEMINI_MODEL = os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL
# Upper bound on rows any validated query may return. The SQL validator adds or
# lowers the query's LIMIT to this value; it never trusts the model to do so.
# Checked here, so a bad value stops startup with a clear message instead of
# failing every request later (or silently disabling the cap).
DEFAULT_MAX_RESULT_ROWS = 500
MAX_RESULT_ROWS_CEILING = 10_000


def parse_int_setting(raw: str | None, *, name: str, default: int, minimum: int, maximum: int) -> int:
    """A whole-number setting. Only plain ASCII digits are accepted: int() alone
    would also take "+5", "1_000" and non-ASCII digits. Missing or blank means
    the default."""
    if raw is None:
        return default
    message = f"{name} must be a whole number from {minimum} to {maximum}."
    if not isinstance(raw, str):
        raise ValueError(message)
    text = raw.strip()
    if not text:
        return default
    if not (text.isascii() and text.isdigit()):
        raise ValueError(message)
    value = int(text)
    if not minimum <= value <= maximum:
        raise ValueError(message)
    return value


def parse_max_result_rows(raw: str | None) -> int:
    return parse_int_setting(
        raw, name="MAX_RESULT_ROWS", default=DEFAULT_MAX_RESULT_ROWS,
        minimum=1, maximum=MAX_RESULT_ROWS_CEILING,
    )


MAX_RESULT_ROWS = parse_max_result_rows(os.getenv("MAX_RESULT_ROWS"))


# Runtime connection pool, per worker process (app/database/session.py).
# Budget: workers x (APP_DB_POOL_SIZE + APP_DB_MAX_OVERFLOW) must stay below
# querymind_app's CONNECTION LIMIT (20 in scripts/app_role.sql): with the
# defaults, 2 workers use at most 20.
APP_DB_POOL_SIZE = parse_int_setting(
    os.getenv("APP_DB_POOL_SIZE"), name="APP_DB_POOL_SIZE", default=5, minimum=1, maximum=50,
)
APP_DB_MAX_OVERFLOW = parse_int_setting(
    os.getenv("APP_DB_MAX_OVERFLOW"), name="APP_DB_MAX_OVERFLOW", default=5, minimum=0, maximum=50,
)


# --------------------------------------------------------------------------
# Query execution (app/services/query_executor.py)
# --------------------------------------------------------------------------
# Validated queries run as a separate, read-only login role with its own
# credentials (see scripts/readonly_role.sql). They never use the runtime or
# owner connections.
# Same server and database as the application; only the role differs.


def build_query_database_url(
    user: str | None,
    password: str | None,
    *,
    host: str | None,
    port: str | None,
    database: str | None,
    other_roles: dict[str, str | None],
) -> URL | None:
    """The query role's URL, or None if it is not configured.

    URL.create escapes the credentials, so any password characters are safe.
    The query role must not be any other configured role (`other_roles` maps
    setting names such as "APP_DB_USER" to user names): that would silently
    give generated SQL that role's privileges.
    """
    if not user and not password:
        return None
    if not user or not password:
        raise DatabaseConfigError("QUERY_DB_USER and QUERY_DB_PASSWORD must be set together.")
    for setting, other in other_roles.items():
        if other and user == other:
            raise DatabaseConfigError(f"QUERY_DB_USER must be a separate read-only role, not {setting}.")
    return URL.create(
        "postgresql+psycopg",
        username=user,
        password=password,
        host=host,
        port=parse_port(port) if port else None,
        database=database,
    )


QUERY_DATABASE_URL = build_query_database_url(
    _setting("QUERY_DB_USER"),
    _setting("QUERY_DB_PASSWORD"),
    host=os.getenv("DB_HOST"),
    port=os.getenv("DB_PORT"),
    database=os.getenv("DB_NAME"),
    other_roles={
        "DB_USER": _setting("DB_USER"),
        "APP_DB_USER": _setting("APP_DB_USER"),
        "OWNER_DB_USER": _setting("OWNER_DB_USER"),
    },
)

# Per-transaction limits. The executor sets the first two with SET LOCAL.
# temp_file_limit can only be set by a superuser, so an administrator sets it
# on the role (scripts/readonly_role.sql); the executor only checks that the
# session has exactly this value and refuses to run otherwise.
QUERY_STATEMENT_TIMEOUT_MS = parse_int_setting(
    os.getenv("QUERY_STATEMENT_TIMEOUT_MS"),
    name="QUERY_STATEMENT_TIMEOUT_MS", default=5_000, minimum=1, maximum=600_000,
)
QUERY_WORK_MEM_KB = parse_int_setting(
    os.getenv("QUERY_WORK_MEM_KB"),
    name="QUERY_WORK_MEM_KB", default=16 * 1024, minimum=64, maximum=1024 * 1024,
)
QUERY_TEMP_FILE_LIMIT_KB = parse_int_setting(
    os.getenv("QUERY_TEMP_FILE_LIMIT_KB"),
    name="QUERY_TEMP_FILE_LIMIT_KB", default=64 * 1024, minimum=1, maximum=100 * 1024 * 1024,
)


# --------------------------------------------------------------------------
# Query approvals (app/services/approval_service.py)
# --------------------------------------------------------------------------
# HMAC key for approval tokens. Not checked here: a missing or weak value must
# not stop the rest of the app, but the approval service refuses to issue or
# accept any token until it is set correctly (fail closed). Never logged.
QUERY_APPROVAL_SECRET = os.getenv("QUERY_APPROVAL_SECRET") or None

QUERY_APPROVAL_TTL_SECONDS = parse_int_setting(
    os.getenv("QUERY_APPROVAL_TTL_SECONDS"),
    name="QUERY_APPROVAL_TTL_SECONDS", default=600, minimum=60, maximum=3600,
)


# --------------------------------------------------------------------------
# Background SQL generation (app/worker, app/services/proposal_jobs.py)
# --------------------------------------------------------------------------
# Redis carries the Celery queue and the short-lived job records. The defaults
# are the development container in docker-compose.yml.
REDIS_HOST = _setting("REDIS_HOST") or "127.0.0.1"
REDIS_PORT = parse_int_setting(
    os.getenv("REDIS_PORT"), name="REDIS_PORT", default=6380, minimum=1, maximum=65535,
)
REDIS_PASSWORD = _setting("REDIS_PASSWORD")  # never logged


def redis_url() -> str:
    """The Redis URL, with the password escaped. Never log it."""
    credentials = f":{quote(REDIS_PASSWORD, safe='')}@" if REDIS_PASSWORD else ""
    return f"redis://{credentials}{REDIS_HOST}:{REDIS_PORT}/0"


# Each limit leaves room for the one before it: a Gemini call gives up after 30
# seconds (app/ai/gemini_provider.py), then Celery interrupts the task (soft
# limit), then it kills the worker process (hard limit).
GENERATION_SOFT_LIMIT_SECONDS = 35
GENERATION_HARD_LIMIT_SECONDS = 45
# A job no worker has picked up by then is reported as failed and never run.
GENERATION_QUEUE_LIMIT_SECONDS = 45
# Redis deletes a job this long after its last change, claimed or not.
PROPOSAL_JOB_TTL_SECONDS = 300
# Unfinished jobs one sign-in session may have. The queue is first come, first
# served, with two Gemini calls at a time (compose.prod.yaml). With 3 jobs of
# someone else ahead of it, a question still starts after one round of calls (35
# seconds at most), before its own 45 run out. With 4 it might not.
MAX_UNFINISHED_JOBS_PER_SESSION = 3


# --------------------------------------------------------------------------
# Authentication (app/auth)
# --------------------------------------------------------------------------
# Read from the environment when first needed (and re-read until valid), not at
# import: a missing value makes the authentication endpoints refuse to work
# (503, fail closed) without stopping the rest of the app from importing, and
# an invalid value stops startup (app/main.py) with a message naming the
# setting. Values are never logged.
#
#   QUERYMIND_PUBLIC_ORIGIN  the exact origin browsers use, scheme://host[:port]
#                            (no path). Unsafe requests must carry this Origin;
#                            other Host headers are refused.
#   QUERYMIND_AUTH_SECRET    HMAC key for CSRF tokens and login-throttle keys.
#                            At least 32 bytes, random, different from
#                            QUERY_APPROVAL_SECRET.
#   SESSION_COOKIE_SECURE    true (default). false is accepted only for a local
#                            http://localhost or http://127.0.0.1 origin.
#   SESSION_IDLE_MINUTES     default 30 (5-240).
#   SESSION_ABSOLUTE_HOURS   default 8 (1-24).

import ipaddress  # noqa: E402 - kept with the section that uses it
from dataclasses import dataclass  # noqa: E402
from datetime import timedelta  # noqa: E402
from urllib.parse import urlsplit  # noqa: E402

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})
SECURE_SESSION_COOKIE = "__Host-qm_session"  # __Host-: Secure, Path=/, no Domain
LOCAL_SESSION_COOKIE = "qm_session"  # plain-HTTP loopback development only
MIN_AUTH_SECRET_BYTES = 32
_SECRET_PLACEHOLDERS = ("change-me", "changeme", "change_me", "placeholder", "example", "your-", "your_", "replace")


class AuthConfigError(ValueError):
    """An authentication setting is missing (`missing=True`: the auth endpoints
    answer 503) or invalid (startup refuses). Names settings, never values."""

    def __init__(self, message: str, *, missing: bool = False) -> None:
        super().__init__(message)
        self.missing = missing


@dataclass(frozen=True, repr=False)
class AuthSettings:
    public_origin: str  # normalised: scheme://host[:port], lower case
    host: str  # the Host header value requests must carry (host[:port])
    secret: bytes = b""  # never log (see __repr__)
    cookie_secure: bool = True
    idle_timeout: timedelta = timedelta(minutes=30)
    absolute_lifetime: timedelta = timedelta(hours=8)

    def __repr__(self) -> str:  # keep the secret out of tracebacks and logs
        return (f"AuthSettings(public_origin={self.public_origin!r}, cookie_secure={self.cookie_secure}, "
                f"idle_timeout={self.idle_timeout}, absolute_lifetime={self.absolute_lifetime})")

    @property
    def https(self) -> bool:
        return self.public_origin.startswith("https://")

    @property
    def cookie_name(self) -> str:
        return SECURE_SESSION_COOKIE if self.cookie_secure else LOCAL_SESSION_COOKIE


def parse_public_origin(raw: str | None) -> tuple[str, str]:
    """(origin, host header) from QUERYMIND_PUBLIC_ORIGIN, or AuthConfigError."""
    name = "QUERYMIND_PUBLIC_ORIGIN"
    if raw is None or not raw.strip():
        raise AuthConfigError(f"{name} is not set.", missing=True)
    text = raw.strip()
    invalid = AuthConfigError(f"{name} must be an origin such as https://querymind.example.com "
                              "(scheme, host and optional port; no path, query or credentials).")
    if not text.isascii() or any(c.isspace() for c in text):
        raise invalid
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        raise invalid from None
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.path not in ("", "/") or parts.query or parts.fragment
            or text.endswith("/") or "@" in parts.netloc):
        raise invalid
    hostname = parts.hostname.lower()
    if ":" in hostname:  # IPv6 literal
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError:
            raise invalid from None
        hostname = f"[{hostname}]"
    default_port = 443 if parts.scheme == "https" else 80
    host = hostname if port in (None, default_port) else f"{hostname}:{port}"
    return f"{parts.scheme}://{host}", host


def _secret_problem(raw: str) -> str | None:
    if len(raw.encode()) < MIN_AUTH_SECRET_BYTES:
        return f"shorter than {MIN_AUTH_SECRET_BYTES} bytes"
    if any(marker in raw.lower() for marker in _SECRET_PLACEHOLDERS):
        return "looks like a placeholder"
    if len(set(raw)) < 16:
        return "too few distinct characters to be random"
    return None


def _parse_bool(raw: str | None, *, name: str, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in ("true", "1", "yes", "on"):
        return True
    if value in ("false", "0", "no", "off"):
        return False
    raise AuthConfigError(f"{name} must be true or false.")


def load_auth_settings() -> AuthSettings:
    """Authentication settings from the environment, validated, or AuthConfigError."""
    origin, host = parse_public_origin(os.getenv("QUERYMIND_PUBLIC_ORIGIN"))
    https = origin.startswith("https://")
    hostname = host.rsplit(":", 1)[0] if not host.startswith("[") else host[: host.index("]") + 1]

    cookie_secure = _parse_bool(os.getenv("SESSION_COOKIE_SECURE"), name="SESSION_COOKIE_SECURE", default=True)
    if not https and cookie_secure:
        raise AuthConfigError(
            "QUERYMIND_PUBLIC_ORIGIN is plain http: browsers do not keep Secure cookies there. Use https, "
            "or (local development only) http://localhost or http://127.0.0.1 with SESSION_COOKIE_SECURE=false.")
    if not cookie_secure and (https or hostname not in LOOPBACK_HOSTS):
        raise AuthConfigError(
            "SESSION_COOKIE_SECURE=false is allowed only with a local http://localhost or "
            "http://127.0.0.1 QUERYMIND_PUBLIC_ORIGIN.")

    try:
        idle = parse_int_setting(os.getenv("SESSION_IDLE_MINUTES"), name="SESSION_IDLE_MINUTES",
                                 default=30, minimum=5, maximum=240)
        absolute = parse_int_setting(os.getenv("SESSION_ABSOLUTE_HOURS"), name="SESSION_ABSOLUTE_HOURS",
                                     default=8, minimum=1, maximum=24)
    except ValueError as exc:
        raise AuthConfigError(str(exc)) from None
    if timedelta(minutes=idle) > timedelta(hours=absolute):
        raise AuthConfigError("SESSION_IDLE_MINUTES must not exceed SESSION_ABSOLUTE_HOURS.")

    raw_secret = os.getenv("QUERYMIND_AUTH_SECRET")
    if raw_secret is None or not raw_secret.strip():
        raise AuthConfigError("QUERYMIND_AUTH_SECRET is not set.", missing=True)
    problem = _secret_problem(raw_secret)
    if problem:
        raise AuthConfigError(f"QUERYMIND_AUTH_SECRET is unusable ({problem}).")
    approval_secret = os.getenv("QUERY_APPROVAL_SECRET")
    if approval_secret and approval_secret == raw_secret:
        raise AuthConfigError("QUERYMIND_AUTH_SECRET must differ from QUERY_APPROVAL_SECRET.")

    return AuthSettings(
        public_origin=origin,
        host=host,
        secret=raw_secret.encode(),
        cookie_secure=cookie_secure,
        idle_timeout=timedelta(minutes=idle),
        absolute_lifetime=timedelta(hours=absolute),
    )


# Interactive API documentation (/docs, /redoc, /openapi.json): off unless
# explicitly enabled. Read at import because FastAPI fixes its routes then.
ENABLE_API_DOCS = _parse_bool(os.getenv("QUERYMIND_ENABLE_DOCS"), name="QUERYMIND_ENABLE_DOCS", default=False)
