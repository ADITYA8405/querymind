"""Request and response contracts for /queries.

Requests are strict and closed (extra="forbid"): an execution request carries
the approval token and nothing else, so a client cannot send SQL, a row limit,
tables or any other execution parameter.
"""

import uuid
from datetime import date, datetime, time
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.services.query_workflow import MAX_REQUEST_LIMIT, MIN_REQUEST_LIMIT


class ProposalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    question: str = Field(min_length=3, max_length=500)
    limit: int = Field(default=10, ge=MIN_REQUEST_LIMIT, le=MAX_REQUEST_LIMIT)


class ExecutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    approval_token: str = Field(min_length=1, max_length=256)


class ProposalTaskResponse(BaseModel):
    task_id: uuid.UUID = Field(description="Names the background job. Not a credential: only the session "
                               "that submitted the question can use it.")


class ProposalStatusResponse(BaseModel):
    task_id: uuid.UUID
    status: Literal["pending", "processing", "completed", "failed"] = Field(
        description="Once completed or failed, claim the job for the proposal or the reason.")


class ReadyProposalResponse(BaseModel):
    status: Literal["ready"] = "ready"
    approval_id: uuid.UUID
    approval_token: str = Field(
        description="Lets the signed-in user who proposed it run this one query, once, "
        "until it expires. Useless to anyone else. Keep it in memory only."
    )
    sql: str = Field(description="The validated SQL. Exactly this runs if approved.")
    explanation: str = Field(description="Model-written; untrusted text, escape before display.")
    tables: list[str]
    row_limit: int
    limit_adjusted: bool
    expires_at: datetime


class ClarificationResponse(BaseModel):
    status: Literal["clarification_required"] = "clarification_required"
    explanation: str
    clarification_question: str


ProposalResponse = Annotated[ReadyProposalResponse | ClarificationResponse, Field(discriminator="status")]


class ExecutionResponse(BaseModel):
    approval_id: uuid.UUID
    columns: list[str]
    rows: list[list[Any]] = Field(description="Numeric values are strings, to keep their exact value.")
    row_count: int
    row_limit: int


class ErrorBody(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorBody


def json_value(value: Any) -> Any:
    """A result value as JSON-safe data without loss: Decimal becomes a plain
    decimal string (never a float, never exponent notation)."""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return value
