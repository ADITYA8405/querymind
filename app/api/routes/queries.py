"""Two-step query workflow. Business logic lives in QueryWorkflow.

1. POST /queries/proposals: question -> validated SQL preview + approval token.
   Nothing is executed.
2. POST /queries/executions: approval token only -> results of exactly the
   approved query, once.

Both require a signed-in session, a valid CSRF token and the configured Origin
(app/auth/web.py). The approval belongs to the user who proposed it: another
user's copy of the token is refused without consuming or locking anything.
"""

from fastapi import APIRouter, Depends, Response

from app.auth.service import AuthenticatedSession
from app.auth.web import require_csrf
from app.database.session import SessionLocal
from app.schemas.query_workflow import (
    ClarificationResponse,
    ErrorResponse,
    ExecutionRequest,
    ExecutionResponse,
    ProposalRequest,
    ProposalResponse,
    ReadyProposalResponse,
    json_value,
)
from app.services.approval_service import ApprovalService
from app.services.query_executor import get_query_executor
from app.services.query_workflow import ClarificationProposal, QueryWorkflow
from app.services.question_service import get_question_service

router = APIRouter(prefix="/queries", tags=["queries"])

_ERRORS = {code: {"model": ErrorResponse} for code in (401, 403, 409, 410, 422, 502, 503, 504)}


def get_query_workflow() -> QueryWorkflow:
    return QueryWorkflow(
        question_service=get_question_service(),
        approvals=ApprovalService(SessionLocal),
        executor_provider=get_query_executor,
    )


@router.post("/proposals", response_model=ProposalResponse, responses=_ERRORS)
def create_proposal(
    request: ProposalRequest,
    response: Response,
    session: AuthenticatedSession = Depends(require_csrf),
    workflow: QueryWorkflow = Depends(get_query_workflow),
):
    proposal = workflow.propose(request.question, request.limit, user_id=session.user.id)
    if isinstance(proposal, ClarificationProposal):
        return ClarificationResponse(
            explanation=proposal.explanation,
            clarification_question=proposal.clarification_question,
        )
    response.headers["Cache-Control"] = "no-store"  # the body holds the approval token
    return ReadyProposalResponse(
        approval_id=proposal.approval_id,
        approval_token=proposal.approval_token,
        sql=proposal.sql,
        explanation=proposal.explanation,
        tables=list(proposal.tables),
        row_limit=proposal.row_limit,
        limit_adjusted=proposal.limit_adjusted,
        expires_at=proposal.expires_at,
    )


@router.post("/executions", response_model=ExecutionResponse, responses=_ERRORS)
def execute_approved_query(
    request: ExecutionRequest,
    response: Response,
    session: AuthenticatedSession = Depends(require_csrf),
    workflow: QueryWorkflow = Depends(get_query_workflow),
):
    outcome = workflow.execute(request.approval_token, user_id=session.user.id)
    response.headers["Cache-Control"] = "no-store"
    return ExecutionResponse(
        approval_id=outcome.approval_id,
        columns=list(outcome.result.columns),
        rows=[[json_value(value) for value in row] for row in outcome.result.rows],
        row_count=outcome.result.row_count,
        row_limit=outcome.row_limit,
    )
