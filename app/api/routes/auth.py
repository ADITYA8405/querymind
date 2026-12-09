"""Sign-in endpoints. There is no registration: accounts are created by the
operator (python -m app.auth.manage).

POST /auth/login    {email, password} -> session cookie + CSRF token
GET  /auth/session  the signed-in user and a CSRF token, or 401
POST /auth/logout   revokes the session and clears the cookie (always 204)

Responses never contain password hashes, session tokens (only the HttpOnly
cookie does) or whether an account exists.
"""

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.auth.passwords import LOGIN_PASSWORD_MAX_LENGTH
from app.auth.service import AuthenticatedSession, AuthService, CsrfError
from app.auth.web import (
    CSRF_HEADER,
    clear_session_cookie,
    current_session,
    get_auth_service,
    session_cookie,
    set_session_cookie,
)
from app.schemas.query_workflow import ErrorResponse

router = APIRouter(prefix="/auth", tags=["auth"])

_ERRORS = {code: {"model": ErrorResponse} for code in (401, 403, 422, 429, 503)}


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    email: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=LOGIN_PASSWORD_MAX_LENGTH, repr=False)


class UserInfo(BaseModel):
    id: uuid.UUID
    email: str
    display_name: str | None


class SessionResponse(BaseModel):
    user: UserInfo
    csrf_token: str = Field(description=f"Send as the {CSRF_HEADER} header on every POST. Keep it in memory only.")
    expires_at: datetime
    idle_expires_at: datetime


def _session_body(auth: AuthService, session: AuthenticatedSession) -> SessionResponse:
    return SessionResponse(
        user=UserInfo(id=session.user.id, email=session.user.email, display_name=session.user.display_name),
        csrf_token=auth.csrf_token(session.token),
        expires_at=session.expires_at,
        idle_expires_at=session.idle_expires_at,
    )


@router.post("/login", response_model=SessionResponse, responses=_ERRORS)
def login(body: LoginRequest, request: Request, response: Response, auth: AuthService = Depends(get_auth_service)):
    session = auth.login(
        body.email,
        body.password,
        client_address=request.client.host if request.client else "unknown",
        presented_token=session_cookie(request, auth.settings),
    )
    set_session_cookie(response, auth.settings, session.token)
    response.headers["Cache-Control"] = "no-store"
    return _session_body(auth, session)


@router.get("/session", response_model=SessionResponse, responses=_ERRORS)
def get_session(
    response: Response,
    session: AuthenticatedSession = Depends(current_session),
    auth: AuthService = Depends(get_auth_service),
):
    response.headers["Cache-Control"] = "no-store"
    return _session_body(auth, session)


@router.post("/logout", status_code=204, responses=_ERRORS)
def logout(request: Request, auth: AuthService = Depends(get_auth_service)):
    token = session_cookie(request, auth.settings)
    session = auth.resolve(token) if token else None
    if session is not None:
        # A live session is only ended with its CSRF token: another site cannot
        # sign the user out (the Origin was checked as well).
        if not auth.csrf_matches(session.token, request.headers.get(CSRF_HEADER)):
            raise CsrfError()
        auth.logout(token)
    response = Response(status_code=204)
    response.headers["Cache-Control"] = "no-store"
    clear_session_cookie(response, auth.settings)
    return response
