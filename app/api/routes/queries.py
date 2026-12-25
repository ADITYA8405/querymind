"""Propose, approve, execute. Business logic lives in QueryWorkflow.

1. POST   /queries/proposals: question -> task id (202), or 429 if this session
          has too many unfinished. A Celery worker asks Gemini in the background.
   GET    /queries/proposals/{task_id}: pending, processing, completed or
          failed. Reads only.
   POST   /queries/proposals/{task_id}/claim: the finished job -> validated SQL
          preview + approval token, a clarification question, or the reason it
          failed. Nothing is executed. Repeating it returns the same approval.
   DELETE /queries/proposals/{task_id}: cancel.
2. POST   /queries/executions: approval token only -> results of exactly the
          approved query, once.

All require a signed-in session; everything but the GET also a valid CSRF token
and the configured Origin (app/auth/web.py). A task id is not a credential:
jobs of any other session answer 404, like ids that do not exist. The approval
belongs to the user who proposed it: another user's copy of the token is
refused without consuming or locking anything.
"""

import uuid

from fastapi import APIRouter, Depends, Response

from app.auth.service import AuthenticatedSession
from app.auth.web import current_session, require_csrf
from app.database.session import SessionLocal
from app.schemas.query_workflow import (
    ClarificationResponse,
    ErrorResponse,
    ExecutionRequest,
    ExecutionResponse,
    ProposalRequest,
    ProposalResponse,
    ProposalStatusResponse,
    ProposalTaskResponse,
    ReadyProposalResponse,
    json_value,
)
from app.services.approval_service import ApprovalService
from app.services.proposal_jobs import get_proposal_jobs
from app.services.query_executor import get_query_executor
from app.services.query_workflow import ClarificationProposal, QueryWorkflow
from app.worker.tasks import enqueue_generation

router = APIRouter(prefix="/queries", tags=["queries"])

_ERRORS = {code: {"model": ErrorResponse} for code in (401, 403, 404, 409, 410, 422, 429, 502, 503, 504)}


def get_query_workflow() -> QueryWorkflow:
    return QueryWorkflow(
        jobs=get_proposal_jobs(),
        enqueue=enqueue_generation,
        approvals=ApprovalService(SessionLocal),
        executor_provider=get_query_executor,
    )


@router.post("/proposals", status_code=202, response_model=ProposalTaskResponse, responses=_ERRORS)
def create_proposal(
    request: ProposalRequest,
    session: AuthenticatedSession = Depends(require_csrf),
    workflow: QueryWorkflow = Depends(get_query_workflow),
):
    return ProposalTaskResponse(
        task_id=workflow.submit(request.question, request.limit, session_id=session.session_id))


@router.get("/proposals/{task_id}", response_model=ProposalStatusResponse, responses=_ERRORS)
def get_proposal_status(
    task_id: uuid.UUID,
    session: AuthenticatedSession = Depends(current_session),
    workflow: QueryWorkflow = Depends(get_query_workflow),
):
    return ProposalStatusResponse(
        task_id=task_id, status=workflow.generation_state(str(task_id), session_id=session.session_id))


@router.delete("/proposals/{task_id}", status_code=204, responses=_ERRORS)
def cancel_proposal(
    task_id: uuid.UUID,
    session: AuthenticatedSession = Depends(require_csrf),
    workflow: QueryWorkflow = Depends(get_query_workflow),
):
    workflow.cancel(str(task_id), session_id=session.session_id)


@router.post("/proposals/{task_id}/claim", response_model=ProposalResponse, responses=_ERRORS)
def claim_proposal(
    task_id: uuid.UUID,
    response: Response,
    session: AuthenticatedSession = Depends(require_csrf),
    workflow: QueryWorkflow = Depends(get_query_workflow),
):
    proposal = workflow.claim(str(task_id), session_id=session.session_id, user_id=session.user.id)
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
