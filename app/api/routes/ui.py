"""Browser interface: two static pages and their assets, served by FastAPI.

The pages (app/static) are plain HTML, CSS and vanilla JavaScript with
Bootstrap 5 CSS vendored under app/static/vendor. /ui is only a client of the
/auth and /queries endpoints. It never builds or runs SQL, holds no
credentials (the session cookie is HttpOnly), and cannot skip the approval
step: the backend stays the authority for validation, approval and execution.

/ui is served only to a signed-in session; anyone else is redirected (303) to
/login, a public page. /static holds no data or secrets and stays public
(the login page needs it).

Everything is same-origin, so the Content-Security-Policy allows only this
server: no inline scripts or styles, no third-party hosts, no framing.
"""

from pathlib import Path

import logging

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.auth.service import AuthError, AuthService
from app.auth.web import get_auth_service, session_cookie
from app.core.config import DatabaseConfigError

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parents[2] / "static"
INDEX_FILE = STATIC_DIR / "index.html"
LOGIN_FILE = STATIC_DIR / "login.html"
UI_PATH = "/ui"
LOGIN_PATH = "/login"
STATIC_PATH = "/static"

CONTENT_SECURITY_POLICY = "; ".join([
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self'",
    "img-src 'self' data:",  # Bootstrap draws some controls with inline SVG data URIs
    "font-src 'self'",
    "connect-src 'self'",
    "base-uri 'none'",
    "form-action 'none'",  # forms are handled by JavaScript, never submitted natively
    "frame-ancestors 'none'",
])

SECURITY_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",  # always revalidate, so an updated UI is picked up
}

router = APIRouter(include_in_schema=False)


def ui_auth_service() -> AuthService | None:
    """The auth service, or None when sign-in is not configured (the login
    page then explains the problem instead of the UI failing with JSON)."""
    try:
        return get_auth_service()
    except AuthError:
        return None


def _signed_in(request: Request, auth: AuthService | None) -> bool:
    if auth is None:
        return False
    try:
        token = session_cookie(request, auth.settings)
        return token is not None and auth.resolve(token) is not None
    except (AuthError, DatabaseConfigError) as exc:  # unavailable: the login page explains
        logger.info("UI requested while sign-in is unavailable (%s)", type(exc).__name__)
        return False


@router.get(UI_PATH)
def ui_page(request: Request, auth: AuthService | None = Depends(ui_auth_service)):
    if not _signed_in(request, auth):
        return RedirectResponse(LOGIN_PATH, status_code=303, headers={"Cache-Control": "no-store"})
    return FileResponse(INDEX_FILE, media_type="text/html; charset=utf-8", headers=SECURITY_HEADERS)


@router.get(LOGIN_PATH)
def login_page() -> FileResponse:
    return FileResponse(LOGIN_FILE, media_type="text/html; charset=utf-8", headers=SECURITY_HEADERS)


class UiStaticFiles(StaticFiles):
    """StaticFiles with the UI's security headers on every response."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers.update(SECURITY_HEADERS)
        return response


def install_ui(app: FastAPI) -> None:
    app.include_router(router)
    app.mount(STATIC_PATH, UiStaticFiles(directory=STATIC_DIR, follow_symlink=False), name="static")
