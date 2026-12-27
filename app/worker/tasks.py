"""The background task: ask Gemini for a SQL proposal and store the answer.

The message in the queue is the task id and nothing else. The question is read
from the job record, and the answer goes back there. The SQL is not validated,
approved or executed here: the API does that when the browser claims the
finished job.

Logs carry task ids and error codes only: never questions, SQL or model text.
"""

import logging

from celery.exceptions import SoftTimeLimitExceeded
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from app.ai.gemini_provider import GeminiError
from app.services.proposal_jobs import TIMEOUT_CODE, ProposalJobs, ProposalQueueError, get_proposal_jobs
from app.services.question_service import MalformedProposalError, QuestionService, get_question_service
from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)


def run_generation(task_id: str, jobs: ProposalJobs, questions: QuestionService) -> None:
    question = jobs.start(task_id)
    if question is None:
        logger.info("Proposal %s skipped: cancelled, out of time or already started", task_id)
        return
    try:
        proposal = questions.propose_sql(question)
    except SoftTimeLimitExceeded:
        code = TIMEOUT_CODE
    except (GeminiError, MalformedProposalError) as exc:
        code = exc.code
    except Exception as exc:  # noqa: BLE001 - the user must get an answer, and the text may hold the question
        logger.error("Proposal %s: unexpected %s", task_id, type(exc).__name__)
        code = GeminiError.code
    else:
        stored = jobs.complete(task_id, proposal)
        logger.info("Proposal %s %s", task_id, "completed" if stored else "dropped: cancelled or out of time")
        return
    jobs.fail(task_id, code)
    logger.warning("Proposal %s failed (%s)", task_id, code)


@celery_app.task(name="querymind.generate_proposal")
def generate_proposal(task_id: str) -> None:
    run_generation(task_id, get_proposal_jobs(), get_question_service())


def enqueue_generation(task_id: str) -> None:
    """Hand the job to a worker, or ProposalQueueError if Redis is down."""
    try:
        generate_proposal.apply_async(args=[task_id], task_id=task_id)
    except (OperationalError, RedisError) as exc:
        logger.error("Could not queue proposal %s: %s", task_id, type(exc).__name__)
        raise ProposalQueueError() from None
