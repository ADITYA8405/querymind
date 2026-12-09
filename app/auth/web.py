"""Authentication in the web layer: settings, dependencies, cookies, and the
browser-security middleware.

Every unsafe request (anything but GET, HEAD, OPTIONS) must carry an Origin
header equal to QUERYMIND_PUBLIC_ORIGIN, and Sec-Fetch-Site, when the
browser sends it, must be same-origin. That is checked before the body is
read, for every route including /auth/login (login CSRF). Requests whose
Host is not the configured one are refused (DNS rebinding, Host-header
tricks); only GET /health/live answers any Host, for liveness probes.

Authenticated unsafe requests also need X-CSRF-Token, an HMAC of the session
token (require_csrf). The session cookie is HttpOnly and SameSite=Strict, and
Secure with the __Host- prefix unless the origin is local plain HTTP.
"""

from __future__ import annotations

import functools
import json
import logging

from fastapi import Depends, Request, Response
from fastapi.responses import JSONResponse

from app.auth.service import (
    AuthenticatedSession,
    AuthError,
    AuthNotConfiguredError,
    AuthService,
    CsrfError,
    NotAuthenticatedError,
    OriginNotAllowedError,
    SessionExpiredError,
)
from app.core import config
from app.core.config import AuthConfigError, AuthSettings
from app.database.session import SessionLocal

logger = logging.getLogger(__name__)

CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
LIVENESS_PATH = "/health/live"

# Added to every response that does not set its own (the UI pages and static
# files set a stricter-for-them CSP and Cache-Control in app/api/routes/ui.py).
DEFAULT_HEADERS = {
    "content-security-policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
    "cache-control": "no-store",
}
HSTS = "max-age=63072000"


@functools.cache
def get_auth_settings() -> AuthSettings:
    """Validated settings, cached once valid (an exception is not cached)."""
    return config.load_auth_settings()


def auth_settings_or_none() -> AuthSettings | None:
    try:
        return get_auth_settings()
    except AuthConfigError:
        return None


def get_auth_service() -> AuthService:
    try:
        settings = get_auth_settings()
    except AuthConfigError as exc:
        logger.error("Authentication is not configured: %s", exc)  # names settings only
        raise AuthNotConfiguredError() from None
    return AuthService(SessionLocal, settings)


# --------------------------------------------------------------------------
# Dependencies
# --------------------------------------------------------------------------

def session_cookie(request: Request, settings: AuthSettings) -> str | None:
    value = request.cookies.get(settings.cookie_name)
    return value or None


def current_session(request: Request, auth: AuthService = Depends(get_auth_service)) -> AuthenticatedSession:
    """The signed-in session, or 401 (not_authenticated / session_expired)."""
    token = session_cookie(request, auth.settings)
    if token is None:
        raise NotAuthenticatedError()
    session = auth.resolve(token)
    if session is None:
        raise SessionExpiredError()
    return session


def require_csrf(
    request: Request,
    session: AuthenticatedSession = Depends(current_session),
    auth: AuthService = Depends(get_auth_service),
) -> AuthenticatedSession:
    """current_session plus a valid X-CSRF-Token: for every state-changing
    request of a signed-in user (the Origin was already checked)."""
    if not auth.csrf_matches(session.token, request.headers.get(CSRF_HEADER)):
        logger.warning("Request refused: CSRF token missing or wrong (session %s)", session.session_id)
        raise CsrfError()
    return session


# --------------------------------------------------------------------------
# Cookies
# --------------------------------------------------------------------------

def set_session_cookie(response: Response, settings: AuthSettings, token: str) -> None:
    response.set_cookie(
        key=settings.cookie_name,
        value=token,
        max_age=int(settings.absolute_lifetime.total_seconds()),
        path="/",
        secure=settings.cookie_secure,
        httponly=True,
        samesite="strict",
    )


def clear_session_cookie(response: Response, settings: AuthSettings) -> None:
    response.delete_cookie(
        key=settings.cookie_name, path="/", secure=settings.cookie_secure, httponly=True, samesite="strict",
    )


def auth_error_response(request: Request, exc: AuthError) -> JSONResponse:
    response = JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message}})
    response.headers["Cache-Control"] = "no-store"
    settings = auth_settings_or_none()
    if isinstance(exc, NotAuthenticatedError) and settings and session_cookie(request, settings):
        clear_session_cookie(response, settings)  # a dead session's cookie is removed
    return response


# --------------------------------------------------------------------------
# Middleware (pure ASGI: runs before the body is read)
# --------------------------------------------------------------------------

class BrowserSecurityMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        settings = auth_settings_or_none()
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        method = scope["method"].upper()
        path = scope.get("path", "")

        refusal = None
        if settings is not None and headers.get("host", "").lower() != settings.host and path != LIVENESS_PATH:
            refusal = (400, "invalid_host", "This server does not answer for that host name.")
        elif method not in SAFE_METHODS:
            if settings is None:
                refusal = (AuthNotConfiguredError.status, AuthNotConfiguredError.code, AuthNotConfiguredError.message)
            elif headers.get("origin") != settings.public_origin or \
                    headers.get("sec-fetch-site", "same-origin") != "same-origin":
                refusal = (OriginNotAllowedError.status, OriginNotAllowedError.code, OriginNotAllowedError.message)
        if refusal is not None:
            status, code, message = refusal
            logger.warning("Request refused before routing: %s %s (%s)", method, path, code)
            body = json.dumps({"error": {"code": code, "message": message}}).encode()
            await self._send_headers(send, settings, status, [(b"content-type", b"application/json"),
                                                              (b"content-length", str(len(body)).encode())])
            await send({"type": "http.response.body", "body": body})
            return None

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message = dict(message)
                message["headers"] = self._with_defaults(list(message.get("headers", [])), settings)
            await send(message)

        return await self.app(scope, receive, send_with_headers)

    @staticmethod
    def _with_defaults(raw_headers, settings):
        present = {k.decode("latin-1").lower() for k, _ in raw_headers}
        for name, value in DEFAULT_HEADERS.items():
            if name not in present:
                raw_headers.append((name.encode(), value.encode()))
        if settings is not None and settings.https and "strict-transport-security" not in present:
            raw_headers.append((b"strict-transport-security", HSTS.encode()))
        return raw_headers

    async def _send_headers(self, send, settings, status, raw_headers):
        await send({"type": "http.response.start", "status": status,
                    "headers": self._with_defaults(raw_headers, settings)})
