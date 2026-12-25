"""Question -> background generation -> validated proposal -> explicit approval
-> one execution.

submit(): checks that a proposal could be approved and executed at all, then
queues the question for a Celery worker, which asks Gemini (app/worker).

claim(): reads the finished job, validates its SQL, stores it and returns a
preview plus a signed approval token. It never executes anything. The worker's
answer is as untrusted as the model that wrote it: it is validated here, and
the token is created here, so it never passes through Redis or the worker.
Claiming a job again, after a database error or a lost response, returns the
same approval, not a second one: the approval's primary key is the task id.

Jobs belong to one sign-in session and approvals to one signed-in user
(session_id and user_id, from the session; never from the request body): only
that session can claim the job, and only that user can consume the approval.

execute(): takes only an approval token. It consumes the approval, re-runs the
*stored* SQL through SqlValidator with the stored row limit, requires the
result to match what was approved exactly, and passes that freshly validated
query to the read-only QueryExecutor. Nothing from the client other than the
token is used; nothing about the query can be changed after approval.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from app.core import config
from app.services.approval_service import (
    ApprovalRevalidationError,
    ApprovalService,
    ConsumedApproval,
)
from app.services.query_executor import (
    QueryExecutionError,
    QueryExecutor,
    QueryExecutorConfigError,
    QueryResult,
)
from app.services.proposal_jobs import ProposalJobs, ProposalQueueError
from app.services.sql_validator import SqlValidationError, SqlValidator, ValidatedQuery

logger = logging.getLogger(__name__)

MIN_REQUEST_LIMIT = 1
MAX_REQUEST_LIMIT = 100


@dataclass(frozen=True)
class ReadyProposal:
    approval_id: uuid.UUID
    approval_token: str
    sql: str  # the validated SQL: exactly what will run if approved
    explanation: str
    tables: tuple[str, ...]
    row_limit: int
    limit_adjusted: bool
    expires_at: datetime


@dataclass(frozen=True)
class ClarificationProposal:
    explanation: str
    clarification_question: str


@dataclass(frozen=True)
class ExecutionOutcome:
    approval_id: uuid.UUID
    result: QueryResult
    row_limit: int


class QueryWorkflow:
    def __init__(
        self,
        *,
        jobs: ProposalJobs,
        enqueue: Callable[[str], None],
        approvals: ApprovalService,
        executor_provider: Callable[[], QueryExecutor],
        validator_factory: Callable[[int], SqlValidator] = lambda max_rows: SqlValidator(max_rows=max_rows),
    ) -> None:
        self._jobs = jobs
        self._enqueue = enqueue
        self._approvals = approvals
        self._executor_provider = executor_provider
        self._validator_factory = validator_factory

    def submit(self, question: str, limit: int, *, session_id: uuid.UUID) -> str:
        """Queue the question and return its task id."""
        if type(limit) is not int or not MIN_REQUEST_LIMIT <= limit <= MAX_REQUEST_LIMIT:
            raise ValueError(f"limit must be from {MIN_REQUEST_LIMIT} to {MAX_REQUEST_LIMIT}")
        # Fail closed before spending a Gemini call: no token without a usable
        # signing key, and no point issuing one that could never execute.
        self._approvals.ensure_configured()
        self._executor()

        task_id = self._jobs.create(session_id=session_id, question=question, limit=limit)
        try:
            self._enqueue(task_id)
        except Exception:
            # It will never run. If removing it fails too, nobody is left waiting
            # for it: the id was never handed out, and asking again makes a new job.
            with contextlib.suppress(ProposalQueueError):
                self._jobs.discard(task_id, session_id=session_id)
            raise
        return task_id

    def generation_state(self, task_id: str, *, session_id: uuid.UUID) -> str:
        return self._jobs.state(task_id, session_id=session_id)

    def cancel(self, task_id: str, *, session_id: uuid.UUID) -> None:
        self._jobs.discard(task_id, session_id=session_id)

    def claim(self, task_id: str, *, session_id: uuid.UUID, user_id: uuid.UUID) -> ReadyProposal | ClarificationProposal:
        """The outcome of a finished job. Safe to repeat."""
        job = self._jobs.result(task_id, session_id=session_id)
        proposal = job.proposal
        if proposal.status == "clarification_required":
            return ClarificationProposal(proposal.explanation, proposal.clarification_question)

        # The requested limit can only lower the global cap, never raise it.
        validated = self._validator_factory(min(job.limit, config.MAX_RESULT_ROWS)).validate(proposal.sql)
        issued = self._approvals.issue(validated, user_id=user_id, question=job.question,
                                       explanation=proposal.explanation, approval_id=uuid.UUID(task_id))
        return ReadyProposal(
            approval_id=issued.approval_id,
            approval_token=issued.token,
            sql=validated.sql,
            explanation=proposal.explanation,
            tables=validated.tables,
            row_limit=validated.row_limit,
            limit_adjusted=validated.limit_adjusted,
            expires_at=issued.expires_at,
        )

    def execute(self, approval_token: str, *, user_id: uuid.UUID) -> ExecutionOutcome:
        # Configuration first, so a misconfigured server does not burn approvals.
        executor = self._executor()
        approval = self._approvals.consume(approval_token, user_id=user_id)  # committed: used from here on

        def outcome(**kwargs) -> None:
            self._approvals.record_outcome(approval.approval_id, user_id=user_id, **kwargs)

        try:
            validated = self._revalidate(approval)
            result = executor.execute(validated)
        except ApprovalRevalidationError:
            outcome(succeeded=False, error_code=ApprovalRevalidationError.code)
            raise
        except QueryExecutionError as exc:
            outcome(succeeded=False, error_code=exc.code.value)
            raise
        except Exception:
            outcome(succeeded=False, error_code="internal_error")
            raise

        outcome(succeeded=True, row_count=result.row_count)
        return ExecutionOutcome(approval.approval_id, result, approval.row_limit)

    def _executor(self) -> QueryExecutor:
        executor = self._executor_provider()
        # Exact type: the read-only executor is the only thing allowed to run SQL.
        if type(executor) is not QueryExecutor:
            raise QueryExecutorConfigError("Approved queries must run through QueryExecutor.")
        return executor

    def _revalidate(self, approval: ConsumedApproval) -> ValidatedQuery:
        """The stored SQL, validated again today, or ApprovalRevalidationError.

        Rules, schema or limits may have changed since the preview; any
        difference from what was approved fails closed.
        """
        if not MIN_REQUEST_LIMIT <= approval.row_limit <= min(MAX_REQUEST_LIMIT, config.MAX_RESULT_ROWS):
            logger.warning("Approval %s refused: row limit exceeds current limits", approval.approval_id)
            raise ApprovalRevalidationError()
        try:
            revalidated = self._validator_factory(approval.row_limit).validate(approval.sql)
        except SqlValidationError as exc:
            logger.warning("Approval %s refused: stored query no longer validates (%s)",
                           approval.approval_id, exc.code)
            raise ApprovalRevalidationError() from None
        if (revalidated.sql, revalidated.row_limit, revalidated.tables) != (
            approval.sql, approval.row_limit, approval.tables,
        ):
            logger.warning("Approval %s refused: revalidated query differs from the approved one",
                           approval.approval_id)
            raise ApprovalRevalidationError()
        return revalidated
