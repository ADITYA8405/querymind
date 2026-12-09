import json

import pytest
from sqlalchemy.orm import Session
from sqlalchemy.pool import Pool

from app.ai.gemini_provider import (
    GeminiAuthenticationError,
    GeminiConfigurationError,
    GeminiProvider,
    GeminiRateLimitError,
    GeminiResponse,
)
from app.schemas.sql_proposal import SqlProposal
from app.services.question_service import (
    MalformedProposalError,
    QuestionService,
    get_question_service,
)
from tests.gemini_fakes import FAKE_API_KEY, RecordingHandler, gemini_json, make_mock_client

READY = {
    "status": "ready",
    "sql": "SELECT city, count(*) AS customers FROM customers GROUP BY city ORDER BY customers DESC LIMIT 1",
    "explanation": "Counts customers per city and returns the largest.",
    "clarification_question": None,
}
CLARIFY = {
    "status": "clarification_required",
    "sql": None,
    "explanation": "Revenue has no agreed definition.",
    "clarification_question": "Do you mean gross sales, completed-payment revenue or net revenue after refunds?",
}


@pytest.fixture(autouse=True)
def forbid_database_access(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("question service must not touch the database")

    monkeypatch.setattr(Pool, "connect", refuse)
    monkeypatch.setattr(Session, "execute", refuse)


class FakeProvider:
    """Records calls and returns canned text or raises a canned error."""

    def __init__(self, result):
        self.result = result
        self.calls = []

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.result, Exception):
            raise self.result
        text = self.result if isinstance(self.result, str) else json.dumps(self.result)
        return GeminiResponse(text=text, model="fake", model_version=None,
                              response_id=None, finish_reason="STOP", usage=None)


def service_returning(result) -> tuple[QuestionService, FakeProvider]:
    provider = FakeProvider(result)
    return QuestionService(provider=provider), provider


# ---------------------------------------------------------------- happy paths

def test_ready_proposal_is_returned():
    service, provider = service_returning(READY)

    proposal = service.propose_sql("Which city has the most customers?")

    assert proposal == SqlProposal(**READY)
    (call,) = provider.calls
    assert call["response_schema"] is SqlProposal
    assert "### customers" in call["prompt"]
    assert "### revenue (status: unresolved)" in call["prompt"]
    assert call["prompt"].endswith("<<<QUESTION\nWhich city has the most customers?\nQUESTION>>>")
    assert "You only propose SQL" in call["system_instruction"]


def test_clarification_is_returned():
    service, _ = service_returning(CLARIFY)

    proposal = service.propose_sql("What was revenue last month?")

    assert proposal.status == "clarification_required"
    assert proposal.sql is None
    assert "gross sales" in proposal.clarification_question


def test_end_to_end_through_the_real_sdk_offline():
    handler = RecordingHandler(gemini_json(READY))
    provider = GeminiProvider(api_key=FAKE_API_KEY, client=make_mock_client(handler))

    proposal = QuestionService(provider=provider).propose_sql("Which city has the most customers?")

    assert proposal.status == "ready"
    sent_schema = handler.last_body["generationConfig"]["responseSchema"]
    assert sent_schema["properties"]["status"]["enum"] == ["ready", "clarification_required"]


# -------------------------------------------------------- malformed responses

@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("not json at all", "Invalid JSON"),
        (json.dumps({**READY, "status": "done"}), "status"),
        (json.dumps({k: v for k, v in READY.items() if k != "explanation"}), "explanation"),
        (json.dumps({**READY, "rows": [1, 2]}), "rows"),
        (json.dumps({**READY, "sql": None}), "requires a non-empty sql"),
        (json.dumps({**READY, "sql": "   "}), "requires a non-empty sql"),
        (json.dumps({**READY, "clarification_question": "Which?"}), "must not include a clarification_question"),
        (json.dumps({**CLARIFY, "clarification_question": None}), "requires a clarification_question"),
        (json.dumps({**CLARIFY, "sql": "SELECT 1"}), "must not include sql"),
        (json.dumps({**READY, "explanation": ""}), "explanation"),
    ],
)
def test_malformed_or_inconsistent_output_is_rejected(text, problem):
    service, _ = service_returning(text)

    with pytest.raises(MalformedProposalError, match="not a valid SQL proposal") as info:
        service.propose_sql("Which city has the most customers?")

    assert problem in str(info.value)


# ------------------------------------------------------------- provider errors

@pytest.mark.parametrize(
    "error",
    [
        GeminiRateLimitError("rate limited", status_code=429),
        GeminiAuthenticationError("bad key", status_code=401),
    ],
)
def test_provider_errors_propagate_unchanged(error):
    service, _ = service_returning(error)

    with pytest.raises(type(error)) as info:
        service.propose_sql("Which city has the most customers?")

    assert info.value is error


def test_missing_key_surfaces_only_when_used():
    service = get_question_service()  # conftest blanks the real key; this must still work

    with pytest.raises(GeminiConfigurationError):
        service.propose_sql("Which city has the most customers?")


# ------------------------------------------------------- no execution, ever

def test_proposed_sql_is_returned_as_text_never_executed():
    dangerous = {**READY, "sql": "DROP TABLE customers"}
    service, _ = service_returning(dangerous)

    proposal = service.propose_sql("Remove all customers")

    # Well-formed is not the same as safe: validation of SQL is a later phase.
    # Here it is only returned as text; the autouse fixture proves nothing ran.
    assert proposal.sql == "DROP TABLE customers"

