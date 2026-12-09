"""Offline stand-ins for the Gemini API, shared by the Gemini tests.

make_mock_client() returns a real google-genai Client whose HTTP traffic goes
to an in-process handler instead of the network, so the SDK's own request
building, response parsing and error classes are exercised for real.
"""

import json

import httpx2
from google import genai
from google.genai import types

FAKE_API_KEY = "test-key-not-real-0000"


class RecordingHandler:
    """Returns queued responses and records every request it receives."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    @property
    def last_body(self) -> dict:
        return json.loads(self.requests[-1].content)


def make_mock_client(handler: RecordingHandler, api_key: str = FAKE_API_KEY) -> genai.Client:
    return genai.Client(
        api_key=api_key,
        vertexai=False,
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(attempts=1),
            httpx_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
        ),
    )


def gemini_ok(text: str | None, *, finish_reason: str = "STOP") -> httpx2.Response:
    parts = [{"text": text}] if text is not None else []
    return httpx2.Response(
        200,
        json={
            "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": finish_reason}],
            "usageMetadata": {"promptTokenCount": 1200, "candidatesTokenCount": 80, "totalTokenCount": 1280},
            "modelVersion": "gemini-3.8-flash-001",
            "responseId": "resp-123",
        },
    )


def gemini_json(payload: dict) -> httpx2.Response:
    return gemini_ok(json.dumps(payload))


def gemini_error(code: int, status: str, message: str, details: list | None = None) -> httpx2.Response:
    error = {"code": code, "message": message, "status": status}
    if details is not None:
        error["details"] = details
    return httpx2.Response(code, json={"error": error})


class FakeProvider:
    """Stands in for GeminiProvider: records calls, returns a canned proposal
    (dict -> JSON text) or raises a canned error. No SDK, no network."""

    def __init__(self, result):
        self.result = result
        self.calls = []

    def generate(self, **kwargs):
        from app.ai.gemini_provider import GeminiResponse

        self.calls.append(kwargs)
        if isinstance(self.result, Exception):
            raise self.result
        text = self.result if isinstance(self.result, str) else json.dumps(self.result)
        return GeminiResponse(text=text, model="fake", model_version=None,
                              response_id=None, finish_reason="STOP", usage=None)


def ready_proposal(sql: str, explanation: str = "Test proposal.") -> dict:
    return {"status": "ready", "sql": sql, "explanation": explanation, "clarification_question": None}


def clarification_proposal(question: str = "Which period do you mean?") -> dict:
    return {"status": "clarification_required", "sql": None,
            "explanation": "The question is ambiguous.", "clarification_question": question}
