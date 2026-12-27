from pydantic import ValidationError

from app.ai.gemini_provider import GeminiProvider
from app.ai.prompt_builder import build_sql_prompt
from app.schemas.sql_proposal import SqlProposal
from app.services.schema_service import SchemaService, get_schema_service


class MalformedProposalError(Exception):
    """The model answered, but not with a valid, consistent SqlProposal."""

    code = "malformed_proposal"


class QuestionService:
    def __init__(
        self,
        schema_service: SchemaService | None = None,
        provider: GeminiProvider | None = None,
    ):
        self._schema_service = schema_service or get_schema_service()
        # Constructing the provider makes no network call and needs no key;
        # a missing GEMINI_API_KEY is reported only when propose_sql() is used.
        self._provider = provider or GeminiProvider()

    def propose_sql(self, question: str) -> SqlProposal:
        """Ask the model for a SQL proposal or a clarification question.

        The returned SQL is only a proposal: it has not been validated for
        safety and is never executed here. Provider failures propagate as
        GeminiError subclasses; unusable model output as MalformedProposalError.
        """
        prompt = build_sql_prompt(question, self._schema_service.get_schema_context())
        response = self._provider.generate(
            system_instruction=prompt.system_instruction,
            prompt=prompt.prompt,
            response_schema=SqlProposal,
        )
        try:
            return SqlProposal.model_validate_json(response.text)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(map(str, e['loc'])) or 'response'}: {e['msg']}" for e in exc.errors()
            )
            raise MalformedProposalError(
                f"Model response is not a valid SQL proposal: {problems}"
            ) from exc


def get_question_service():
    return QuestionService()
