"""Map service errors to safe JSON responses: {"error": {"code", "message"}}.

Messages are fixed text (or SqlValidationError's message, which is written to
be shown). Exception details, SQL, tokens and provider text never reach a client.
"""

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.ai.gemini_provider import (
    GeminiAuthenticationError,
    GeminiConfigurationError,
    GeminiError,
    GeminiRateLimitError,
    GeminiTimeoutError,
    GeminiUnavailableError,
)
from app.auth.service import AuthError
from app.auth.web import auth_error_response
from app.core.config import AuthConfigError, DatabaseConfigError
from app.services.approval_service import (
    ApprovalAlreadyUsedError,
    ApprovalConfigError,
    ApprovalError,
    ApprovalExpiredError,
    ApprovalRevalidationError,
    ApprovalStoreError,
    InvalidApprovalError,
)
from app.services.query_executor import (
    QueryExecutionError,
    QueryExecutionErrorCode,
    QueryExecutorConfigError,
)
from app.services.question_service import MalformedProposalError
from app.services.sql_validator import SqlValidationError

logger = logging.getLogger(__name__)

_APPROVAL_STATUS = {
    ApprovalConfigError: 503,
    InvalidApprovalError: 403,
    ApprovalExpiredError: 410,
    ApprovalAlreadyUsedError: 409,
    ApprovalRevalidationError: 409,
    ApprovalStoreError: 503,
}

# (status, code, message) per Gemini error; most specific class first.
_GEMINI = [
    (GeminiConfigurationError, 503, "model_not_configured", "The language model is not configured on this server."),
    (GeminiAuthenticationError, 503, "model_not_configured", "The language model is not configured on this server."),
    (GeminiRateLimitError, 503, "model_rate_limited", "The language model is busy. Try again later."),
    (GeminiTimeoutError, 504, "model_timeout", "The language model did not respond in time."),
    (GeminiUnavailableError, 503, "model_unavailable", "The language model is temporarily unavailable."),
    (GeminiError, 502, "model_error", "The language model could not produce a proposal."),
]

_EXECUTION_STATUS = {
    QueryExecutionErrorCode.TIMEOUT: 504,
    QueryExecutionErrorCode.DATABASE_UNAVAILABLE: 503,
    QueryExecutionErrorCode.UNSAFE_SESSION: 503,
}


def error_response(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


async def _approval_error(request: Request, exc: ApprovalError) -> JSONResponse:
    return error_response(_APPROVAL_STATUS.get(type(exc), 400), exc.code, exc.message)


async def _validation_error(request: Request, exc: SqlValidationError) -> JSONResponse:
    # Code and message only: the rejected SQL is never returned.
    return error_response(422, exc.code.value, exc.message)


async def _malformed_proposal(request: Request, exc: MalformedProposalError) -> JSONResponse:
    return error_response(502, "malformed_proposal", "The language model returned an unusable proposal.")
 

async def _gemini_error(request: Request, exc: GeminiError) -> JSONResponse:
    for cls, status, code, message in _GEMINI:
        if isinstance(exc, cls):
            return error_response(status, code, message)
    raise AssertionError("unreachable")  # pragma: no cover


async def _execution_error(request: Request, exc: QueryExecutionError) -> JSONResponse:
    return error_response(_EXECUTION_STATUS.get(exc.code, 422), exc.code.value, exc.message)


async def _executor_config_error(request: Request, exc: QueryExecutorConfigError) -> JSONResponse:
    logger.error("Query execution is not configured: %s", exc)  # fixed text, no credentials
    return error_response(503, "execution_not_configured", "Query execution is not configured on this server.")


async def _request_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    # FastAPI's default echoes the submitted input; return locations and reasons only.
    fields = [
        {"loc": [str(part) for part in error.get("loc", ())], "msg": str(error.get("msg", ""))}
        for error in exc.errors()
    ]
    return JSONResponse(
        status_code=422,
        content={"error": {"code": "invalid_request", "message": "The request is not valid.", "fields": fields}},
    )


async def _database_config_error(request: Request, exc: DatabaseConfigError) -> JSONResponse:
    # The message names settings only (never values); keep it in the server log.
    logger.error("Database is not configured correctly: %s", exc)
    return error_response(503, "database_not_configured", "The database connection is not configured on this server.")


async def _auth_error(request: Request, exc: AuthError) -> JSONResponse:
    return auth_error_response(request, exc)


async def _auth_config_error(request: Request, exc: AuthConfigError) -> JSONResponse:
    logger.error("Authentication is not configured correctly: %s", exc)  # names settings only
    return error_response(503, "auth_not_configured", "Sign-in is not configured on this server.")


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AuthError, _auth_error)
    app.add_exception_handler(AuthConfigError, _auth_config_error)
    app.add_exception_handler(DatabaseConfigError, _database_config_error)
    app.add_exception_handler(ApprovalError, _approval_error)
    app.add_exception_handler(SqlValidationError, _validation_error)
    app.add_exception_handler(MalformedProposalError, _malformed_proposal)
    app.add_exception_handler(GeminiError, _gemini_error)
    app.add_exception_handler(QueryExecutionError, _execution_error)
    app.add_exception_handler(QueryExecutorConfigError, _executor_config_error)
    app.add_exception_handler(RequestValidationError, _request_validation_error)
