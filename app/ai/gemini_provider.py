"""Thin wrapper around the official google-genai SDK (Gemini Developer API).

Knows nothing about SQL, schemas or business rules: it sends a system
instruction and a prompt to the configured model and returns the text plus
metadata, or raises one of the GeminiError subclasses below.

Deliberate choices:
- Developer API only (api_key, vertexai=False); never Vertex AI.
- The client is created on first use, so a missing key fails only when Gemini
  is actually called, not at import time.
- No automatic retries and no fallback model: each call is one request, and
  the caller decides what to do with a retryable error.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel

from app.ai.gemini_schema import to_gemini_response_schema
from app.core import config

DEFAULT_TIMEOUT_SECONDS = 30.0

try:  # the SDK's HTTP backend; timeouts/network failures surface as these
    import httpx2 as _httpx2

    _TRANSPORT_ERRORS: tuple[type[Exception], ...] = (_httpx2.TransportError,)
    _TIMEOUT_ERRORS: tuple[type[Exception], ...] = (_httpx2.TimeoutException,)
except ImportError:  # pragma: no cover - depends on SDK internals
    _TRANSPORT_ERRORS, _TIMEOUT_ERRORS = (), ()
try:  # the SDK falls back to httpx when httpx2 is unavailable
    import httpx as _httpx

    _TRANSPORT_ERRORS += (_httpx.TransportError,)
    _TIMEOUT_ERRORS += (_httpx.TimeoutException,)
except ImportError:
    pass


# --------------------------------------------------------------------------
# Errors. Messages are written here, never copied from the request, so the API
# key cannot leak into them; provider text is included only after redaction.
# --------------------------------------------------------------------------

class GeminiError(Exception):
    """Base class. `retryable` tells the caller whether trying later may help;
    `code` is the stable, client-safe name of the failure (app/api/errors.py)."""

    retryable = False
    code = "model_error"

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class GeminiConfigurationError(GeminiError):
    """Gemini is not configured (e.g. GEMINI_API_KEY is missing)."""

    code = "model_not_configured"


class GeminiAuthenticationError(GeminiError):
    """The API key was rejected or lacks permission."""

    code = "model_not_configured"


class GeminiRateLimitError(GeminiError):
    """Rate limit or quota exhausted (HTTP 429)."""

    retryable = True
    code = "model_rate_limited"


class GeminiTimeoutError(GeminiError):
    """The request did not complete in time."""

    retryable = True
    code = "model_timeout"


class GeminiUnavailableError(GeminiError):
    """Temporary provider or network failure (5xx, connection errors)."""

    retryable = True
    code = "model_unavailable"


class GeminiRequestError(GeminiError):
    """The request was rejected (bad argument, unknown model, ...)."""


class GeminiResponseError(GeminiError):
    """The model returned no usable text (e.g. blocked or empty)."""


# --------------------------------------------------------------------------
# Result
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class TokenUsage:
    prompt_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None


@dataclass(frozen=True)
class GeminiResponse:
    text: str
    model: str  # the model requested
    model_version: str | None  # the model version that answered, if reported
    response_id: str | None
    finish_reason: str | None
    usage: TokenUsage | None


# --------------------------------------------------------------------------
# Provider
# --------------------------------------------------------------------------

class GeminiProvider:
    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        client: genai.Client | None = None,
    ) -> None:
        self._api_key = api_key if api_key is not None else config.GEMINI_API_KEY
        self.model = model or config.GEMINI_MODEL
        self.timeout_seconds = timeout_seconds
        self._client = client

    def __repr__(self) -> str:  # never show the key
        return f"GeminiProvider(model={self.model!r}, timeout_seconds={self.timeout_seconds})"

    def _get_client(self) -> genai.Client:
        if self._client is None:
            if not self._api_key or not self._api_key.strip():
                raise GeminiConfigurationError(
                    "GEMINI_API_KEY is not set. Add it to the environment (see .env.example) "
                    "to use the Gemini provider."
                )
            self._client = genai.Client(
                api_key=self._api_key,
                vertexai=False,
                http_options=types.HttpOptions(
                    timeout=int(self.timeout_seconds * 1000),  # the SDK expects milliseconds
                    retry_options=types.HttpRetryOptions(attempts=1),  # one attempt, no retries
                ),
            )
        return self._client

    def generate(
        self,
        *,
        system_instruction: str,
        prompt: str,
        response_schema: type[BaseModel] | None = None,
    ) -> GeminiResponse:
        """Send one request. With response_schema, Gemini is asked for JSON matching it.

        The model's schema is reduced to the keywords Gemini accepts before
        sending. The returned text is not validated here; callers validate it
        against their own (unchanged, strict) model. The SDK's own `parsed`
        is not used because it silently becomes None on mismatch.
        """
        client = self._get_client()
        generation_config = types.GenerateContentConfig(system_instruction=system_instruction)
        if response_schema is not None:
            generation_config.response_mime_type = "application/json"
            generation_config.response_schema = to_gemini_response_schema(response_schema)

        try:
            response = client.models.generate_content(
                model=self.model, contents=prompt, config=generation_config
            )
        except genai_errors.APIError as exc:
            raise self._translate_api_error(exc) from exc
        except _TIMEOUT_ERRORS as exc:
            raise GeminiTimeoutError(
                f"Gemini did not respond within {self.timeout_seconds:g} seconds."
            ) from exc
        except _TRANSPORT_ERRORS as exc:
            raise GeminiUnavailableError(
                f"Could not reach the Gemini API ({type(exc).__name__})."
            ) from exc

        return self._to_result(response)

    # ------------------------------------------------------------- helpers

    def _redact(self, text: str | None) -> str:
        text = text or ""
        if self._api_key:
            text = text.replace(self._api_key, "[REDACTED]")
        return text[:300]

    def _translate_api_error(self, exc: genai_errors.APIError) -> GeminiError:
        code = exc.code
        detail = self._redact(exc.message)
        suffix = f" ({exc.status}: {detail})" if detail else f" ({exc.status})"

        # Gemini reports an invalid key as 400 INVALID_ARGUMENT with reason API_KEY_INVALID.
        if code in (401, 403) or "API_KEY_INVALID" in str(exc.details) or "API key not valid" in detail:
            return GeminiAuthenticationError(
                "Gemini rejected the API key or the key lacks permission. Check GEMINI_API_KEY.",
                status_code=code,
            )
        if code == 429:
            return GeminiRateLimitError(
                "Gemini rate limit or quota exceeded; try again later." + suffix, status_code=code
            )
        if code in (408, 504):
            return GeminiTimeoutError("Gemini timed out processing the request." + suffix, status_code=code)
        if code is not None and code >= 500:
            return GeminiUnavailableError(
                "Gemini is temporarily unavailable; try again later." + suffix, status_code=code
            )
        if code == 404:
            return GeminiRequestError(
                f"Gemini model {self.model!r} was not found or is not available to this key." + suffix,
                status_code=code,
            )
        return GeminiRequestError("Gemini rejected the request." + suffix, status_code=code)

    def _to_result(self, response: Any) -> GeminiResponse:
        candidates = getattr(response, "candidates", None) or []
        finish = getattr(candidates[0], "finish_reason", None) if candidates else None
        finish_reason = getattr(finish, "name", None) or (str(finish) if finish else None)

        text = response.text
        if not text or not text.strip():
            feedback = getattr(response, "prompt_feedback", None)
            block = getattr(getattr(feedback, "block_reason", None), "name", None)
            reason = f"blocked: {block}" if block else f"finish reason: {finish_reason or 'unknown'}"
            raise GeminiResponseError(f"Gemini returned no text ({reason}).")

        usage_md = getattr(response, "usage_metadata", None)
        usage = (
            TokenUsage(
                prompt_tokens=usage_md.prompt_token_count,
                output_tokens=usage_md.candidates_token_count,
                total_tokens=usage_md.total_token_count,
            )
            if usage_md is not None
            else None
        )
        return GeminiResponse(
            text=text,
            model=self.model,
            model_version=getattr(response, "model_version", None),
            response_id=getattr(response, "response_id", None),
            finish_reason=finish_reason,
            usage=usage,
        )
