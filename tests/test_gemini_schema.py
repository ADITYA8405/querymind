"""Gemini response-schema compatibility, checked on the request the real SDK sends (offline)."""

import json
import re

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from app.ai.gemini_provider import GeminiProvider
from app.ai.gemini_schema import GEMINI_SCHEMA_FIELDS, to_gemini_response_schema
from app.schemas.sql_proposal import SqlProposal
from app.services.question_service import MalformedProposalError, QuestionService
from tests.gemini_fakes import FAKE_API_KEY, RecordingHandler, gemini_json, gemini_ok, make_mock_client

READY = {"status": "ready", "sql": "SELECT count(*) FROM customers",
         "explanation": "Counts customers.", "clarification_question": None}
CLARIFY = {"status": "clarification_required", "sql": None,
           "explanation": "Revenue has no agreed definition.",
           "clarification_question": "Gross sales, completed-payment revenue or net after refunds?"}


class Line(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product: str
    quantity: int


class Nested(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lines: list[Line]
    note: str | None


def sent_schema(response_schema, reply=None) -> dict:
    handler = RecordingHandler(reply or gemini_ok("{}"))
    provider = GeminiProvider(api_key=FAKE_API_KEY, client=make_mock_client(handler))
    provider.generate(system_instruction="s", prompt="p", response_schema=response_schema)
    return handler.last_body["generationConfig"]["responseSchema"]


def schema_keywords(schema) -> set[str]:
    """Every keyword used anywhere in a schema; names under `properties` are skipped."""
    found = set()
    if isinstance(schema, dict):
        for key, value in schema.items():
            found.add(key)
            subs = value.values() if key == "properties" else value if isinstance(value, list) else [value]
            for sub in subs:
                found |= schema_keywords(sub)
    return found


def camel(name: str) -> str:
    # The SDK serialises Schema fields in snake_case; the API accepts either form.
    return re.sub(r"_([a-z])", lambda m: m.group(1).upper(), name)


def proposal_service(*replies) -> QuestionService:
    handler = RecordingHandler(*replies)
    return QuestionService(provider=GeminiProvider(api_key=FAKE_API_KEY, client=make_mock_client(handler)))


# ------------------------------------------------- the reported incompatibility

def test_strict_model_emits_additional_properties_that_gemini_rejects():
    """Root cause: extra="forbid" -> additionalProperties: false, unknown to Gemini's Schema."""
    assert SqlProposal.model_json_schema()["additionalProperties"] is False
    assert "additionalProperties" not in GEMINI_SCHEMA_FIELDS


def test_sdk_would_forward_it_if_given_the_model_directly():
    """google-genai 3.7.0's Developer-API guard misses a *false* value, so it is sent as-is."""
    from google.genai import types

    handler = RecordingHandler(gemini_ok("{}"))
    client = make_mock_client(handler)
    client.models.generate_content(
        model="m", contents="p",
        config=types.GenerateContentConfig(response_mime_type="application/json", response_schema=SqlProposal),
    )
    assert "additional_properties" in handler.last_body["generationConfig"]["responseSchema"]


def test_additional_properties_is_not_sent():
    schema = sent_schema(SqlProposal)
    assert "additionalProperties" not in json.dumps(schema)
    assert "additional_properties" not in json.dumps(schema)


# --------------------------------------------- everything sent is API-compatible

@pytest.mark.parametrize("model", [SqlProposal, Nested])
def test_every_keyword_sent_is_a_documented_gemini_schema_field(model):
    keywords = {camel(k) for k in schema_keywords(sent_schema(model))}
    assert keywords <= GEMINI_SCHEMA_FIELDS, keywords - GEMINI_SCHEMA_FIELDS


def test_nested_models_are_inlined_and_cleaned():
    schema = sent_schema(Nested)
    text = json.dumps(schema)
    assert "$ref" not in text and "$defs" not in text
    assert "additional" not in text
    line = schema["properties"]["lines"]["items"]
    assert set(line["properties"]) == {"product", "quantity"}
    assert schema["properties"]["note"]["nullable"] is True


def test_sent_schema_keeps_what_guides_the_model():
    schema = sent_schema(SqlProposal)
    props = schema["properties"]
    assert schema["required"] == ["status", "sql", "explanation", "clarification_question"]
    assert props["status"]["enum"] == ["ready", "clarification_required"]
    assert props["sql"]["nullable"] is True and props["clarification_question"]["nullable"] is True
    assert all(props[name]["description"] for name in props)


def test_conversion_does_not_touch_the_model():
    to_gemini_response_schema(SqlProposal)
    assert SqlProposal.model_config["extra"] == "forbid"
    assert SqlProposal.model_json_schema()["additionalProperties"] is False


# ----------------------------------------- local validation is still the gate

def test_ready_response_is_parsed():
    proposal = proposal_service(gemini_json(READY)).propose_sql("How many customers are there?")
    assert proposal == SqlProposal(**READY)


def test_clarification_response_is_parsed():
    proposal = proposal_service(gemini_json(CLARIFY)).propose_sql("What was revenue last month?")
    assert proposal.status == "clarification_required"
    assert proposal.sql is None
    assert proposal.clarification_question.startswith("Gross sales")


def test_malformed_json_is_rejected():
    with pytest.raises(MalformedProposalError, match="Invalid JSON"):
        proposal_service(gemini_ok('{"status": "ready", "sql": ')).propose_sql("How many customers?")


def test_unknown_fields_are_still_rejected_locally():
    """Gemini is no longer told additionalProperties=false, but Pydantic still forbids extras."""
    with pytest.raises(MalformedProposalError, match="rows"):
        proposal_service(gemini_json({**READY, "rows": [[100]]})).propose_sql("How many customers?")


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({**READY, "sql": None}, "requires a non-empty sql"),
        ({**READY, "clarification_question": "Which?"}, "must not include a clarification_question"),
        ({**CLARIFY, "sql": "SELECT 1"}, "must not include sql"),
        ({**CLARIFY, "clarification_question": None}, "requires a clarification_question"),
        ({**READY, "explanation": "   "}, "explanation"),
        ({**READY, "status": "executed"}, "status"),
    ],
)
def test_original_strict_rules_still_apply(payload, message):
    with pytest.raises(ValidationError, match=message):
        SqlProposal.model_validate_json(json.dumps(payload))
    with pytest.raises(MalformedProposalError, match=message):
        proposal_service(gemini_json(payload)).propose_sql("How many customers?")
