"""GeminiProvider against the real google-genai SDK, with HTTP served offline."""

import httpx2
import pytest
from google import genai
from google.genai import types
from pydantic import BaseModel

from app.ai import gemini_provider
from app.ai.gemini_provider import (
    GeminiAuthenticationError,
    GeminiConfigurationError,
    GeminiProvider,
    GeminiRateLimitError,
    GeminiRequestError,
    GeminiResponseError,
    GeminiTimeoutError,
    GeminiUnavailableError,
)
from app.core import config
from tests.gemini_fakes import (
    FAKE_API_KEY,
    RecordingHandler,
    gemini_error,
    gemini_ok,
    make_mock_client,
)


class Answer(BaseModel):
    answer: str


def provider_with(handler, **kwargs) -> GeminiProvider:
    return GeminiProvider(api_key=FAKE_API_KEY, client=make_mock_client(handler), **kwargs)


def call(provider, schema=Answer):
    return provider.generate(system_instruction="system rules", prompt="the prompt", response_schema=schema)


# ------------------------------------------------------------ configuration

def test_missing_key_fails_on_use_not_construction():
    provider = GeminiProvider()  # conftest blanks the real key

    with pytest.raises(GeminiConfigurationError, match="GEMINI_API_KEY is not set"):
        call(provider)


def test_blank_key_is_treated_as_missing():
    with pytest.raises(GeminiConfigurationError):
        call(GeminiProvider(api_key="   "))


def test_model_comes_from_configuration(monkeypatch):
    assert config.DEFAULT_GEMINI_MODEL == "gemini-3.5-flash"
    assert GeminiProvider().model == config.GEMINI_MODEL

    monkeypatch.setattr(config, "GEMINI_MODEL", "gemini-custom-model")
    assert GeminiProvider().model == "gemini-custom-model"
    assert GeminiProvider(model="explicit").model == "explicit"


def test_client_uses_developer_api_with_timeout_and_no_retries(monkeypatch):
    created = {}
    mock_client = make_mock_client(RecordingHandler(gemini_ok('{"answer": "x"}')))  # before patching

    def fake_client(**kwargs):
        created.update(kwargs)
        return mock_client

    monkeypatch.setattr(gemini_provider.genai, "Client", fake_client)
    monkeypatch.setattr(config, "GEMINI_API_KEY", FAKE_API_KEY)

    call(GeminiProvider(timeout_seconds=12.5))

    assert created["api_key"] == FAKE_API_KEY
    assert created["vertexai"] is False
    options = created["http_options"]
    assert options.timeout == 12_500  # milliseconds
    assert options.retry_options.attempts == 1


def test_repr_never_shows_the_key():
    assert FAKE_API_KEY not in repr(GeminiProvider(api_key=FAKE_API_KEY))


# ---------------------------------------------------------------- success

def test_successful_structured_request_and_metadata():
    handler = RecordingHandler(gemini_ok('{"answer": "42"}'))

    result = call(provider_with(handler, model="gemini-3.8-flash"))

    assert result.text == '{"answer": "42"}'
    assert result.model == "gemini-3.8-flash"
    assert result.model_version == "gemini-3.8-flash-001"
    assert result.response_id == "resp-123"
    assert result.finish_reason == "STOP"
    assert (result.usage.prompt_tokens, result.usage.output_tokens, result.usage.total_tokens) == (1200, 80, 1280)

    (request,) = handler.requests
    assert request.url.host == "generativelanguage.googleapis.com"  # Developer API, not Vertex
    assert request.url.path.endswith("/models/gemini-3.8-flash:generateContent")
    assert request.headers["x-goog-api-key"] == FAKE_API_KEY
    assert FAKE_API_KEY not in str(request.url)
    body = handler.last_body
    assert body["systemInstruction"]["parts"][0]["text"] == "system rules"
    assert body["contents"][0]["parts"][0]["text"] == "the prompt"
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert body["generationConfig"]["responseSchema"]["required"] == ["answer"]


def test_without_schema_no_json_mode_is_requested():
    handler = RecordingHandler(gemini_ok("plain text"))

    result = call(provider_with(handler), schema=None)

    assert result.text == "plain text"
    assert "responseMimeType" not in handler.last_body.get("generationConfig", {})


# ----------------------------------------------------------- provider errors

@pytest.mark.parametrize(
    ("response", "expected", "retryable"),
    [
        (gemini_error(401, "UNAUTHENTICATED", "Request is missing a valid API key."), GeminiAuthenticationError, False),
        (gemini_error(403, "PERMISSION_DENIED", "Permission denied."), GeminiAuthenticationError, False),
        (gemini_error(400, "INVALID_ARGUMENT", "API key not valid. Please pass a valid API key.",
                      [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}]),
         GeminiAuthenticationError, False),
        (gemini_error(429, "RESOURCE_EXHAUSTED", "Quota exceeded."), GeminiRateLimitError, True),
        (gemini_error(500, "INTERNAL", "Internal error."), GeminiUnavailableError, True),
        (gemini_error(503, "UNAVAILABLE", "The model is overloaded."), GeminiUnavailableError, True),
        (gemini_error(504, "DEADLINE_EXCEEDED", "Deadline exceeded."), GeminiTimeoutError, True),
        (gemini_error(404, "NOT_FOUND", "models/x is not found."), GeminiRequestError, False),
        (gemini_error(400, "INVALID_ARGUMENT", "Invalid schema."), GeminiRequestError, False),
    ],
)
def test_api_errors_are_translated_without_retries(response, expected, retryable):
    handler = RecordingHandler(response)

    with pytest.raises(expected) as info:
        call(provider_with(handler))

    assert info.value.retryable is retryable
    assert info.value.status_code == response.status_code
    assert len(handler.requests) == 1  # no automatic retry


def test_authentication_error_message_is_generic():
    handler = RecordingHandler(gemini_error(401, "UNAUTHENTICATED", f"bad key {FAKE_API_KEY}"))

    with pytest.raises(GeminiAuthenticationError) as info:
        call(provider_with(handler))

    assert FAKE_API_KEY not in str(info.value)
    assert "GEMINI_API_KEY" in str(info.value)


def test_api_key_is_redacted_from_provider_messages():
    handler = RecordingHandler(gemini_error(429, "RESOURCE_EXHAUSTED", f"quota for key {FAKE_API_KEY}"))

    with pytest.raises(GeminiRateLimitError) as info:
        call(provider_with(handler))

    assert FAKE_API_KEY not in str(info.value)
    assert "[REDACTED]" in str(info.value)


def test_network_timeout_becomes_timeout_error():
    handler = RecordingHandler(httpx2.ReadTimeout("read timed out"))

    with pytest.raises(GeminiTimeoutError, match="did not respond within 30 seconds") as info:
        call(provider_with(handler))

    assert info.value.retryable
    assert len(handler.requests) == 1


def test_connection_failure_becomes_unavailable_error():
    handler = RecordingHandler(httpx2.ConnectError("connection refused"))

    with pytest.raises(GeminiUnavailableError, match="Could not reach the Gemini API"):
        call(provider_with(handler))


@pytest.mark.parametrize(
    "response",
    [
        gemini_ok(None, finish_reason="SAFETY"),
        gemini_ok("   "),
        httpx2.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}}),
    ],
)
def test_empty_or_blocked_response_is_an_error(response):
    with pytest.raises(GeminiResponseError, match="returned no text"):
        call(provider_with(RecordingHandler(response)))


def test_real_network_is_blocked_in_tests():
    """Safety net from conftest: a client without a mock transport cannot reach Google."""
    client = genai.Client(
        api_key=FAKE_API_KEY, vertexai=False,
        http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=1)),
    )
    with pytest.raises(AssertionError, match="must not make real HTTP requests"):
        call(GeminiProvider(api_key=FAKE_API_KEY, client=client))
