"""The structured answer the model must return for a question.

The same class is sent to Gemini as the response schema and used to validate
what comes back. Gemini's structured output does not enforce every rule
(string lengths, cross-field consistency), so validation here is the real gate.

A valid SqlProposal is only well-formed. The SQL in it has not been checked
for safety or correctness and has not been executed.
"""

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SqlProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    status: Literal["ready", "clarification_required"] = Field(
        description="'ready' if a SQL query is proposed; 'clarification_required' if the question "
        "cannot be answered without more information from the user."
    )
    sql: str | None = Field(
        description="One PostgreSQL SELECT query when status is 'ready'; null otherwise."
    )
    explanation: str = Field(
        min_length=1,
        description="What the query computes and any assumptions it makes, or why clarification is needed.",
    )
    clarification_question: str | None = Field(
        description="A single question for the user when status is 'clarification_required'; null otherwise."
    )

    @model_validator(mode="after")
    def _status_matches_fields(self) -> Self:
        if self.status == "ready":
            if not self.sql:
                raise ValueError("status 'ready' requires a non-empty sql")
            if self.clarification_question:
                raise ValueError("status 'ready' must not include a clarification_question")
        else:
            if not self.clarification_question:
                raise ValueError("status 'clarification_required' requires a clarification_question")
            if self.sql:
                raise ValueError("status 'clarification_required' must not include sql")
        return self
