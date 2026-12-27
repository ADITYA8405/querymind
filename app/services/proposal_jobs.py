"""Background SQL generation jobs: short-lived records in Redis.

One job is one submission: asking the same question twice makes two jobs, so
one browser tab can never cancel or collect another tab's. The record is a
Redis hash:

    querymind:proposal:<task id>
        session_id, question, limit      written once, by the API
        state                            pending -> processing -> completed | failed
        since                            when it entered that state (Redis clock)
        proposal | error                 the model's answer | a stable error code

The API creates, reads and cancels jobs; the worker moves them forward. States
never go back, and Redis deletes every record PROPOSAL_JOB_TTL_SECONDS after
its last change.

Fairness: a session may have MAX_UNFINISHED_JOBS_PER_SESSION pending or
processing jobs. querymind:proposal-session:<session id> is the set of its
recent task ids; create() looks each one up and counts those still unfinished.
There is no counter to keep in step, so a job that finished, failed, was
cancelled, expired or lost its worker stops counting by itself.

Ownership: a task id is not a credential. Every read by the API also needs the
id of the sign-in session that created the job (user_sessions.id, not the
cookie value). Someone else's job looks exactly like one that does not exist.

At most one Gemini call per job: start() succeeds once, so a message that is
delivered twice, or after the job was cancelled, does nothing. A job whose
worker died is not re-run; it is reported as failed once its time is up.

Why not a Celery result backend: it reports an unknown id as PENDING, has no
notion of an owner, and stores exception text and tracebacks.

Nothing here is trusted later: the API validates the stored SQL again before
it issues an approval. No session cookie, CSRF token, approval token, password
or API key is ever written to Redis.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import uuid
from dataclasses import dataclass

from pydantic import ValidationError
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

from app.core import config
from app.schemas.sql_proposal import SqlProposal

logger = logging.getLogger(__name__)

PENDING, PROCESSING, COMPLETED, FAILED = "pending", "processing", "completed", "failed"
REDIS_TIMEOUT_SECONDS = 2

# An unfinished job older than this has failed: no worker took it, or the
# worker that did is gone (the hard limit would have killed it by now).
_TIME_ALLOWED = {
    PENDING: config.GENERATION_QUEUE_LIMIT_SECONDS,
    PROCESSING: config.GENERATION_HARD_LIMIT_SECONDS,
}
TIMEOUT_CODE = "generation_timeout"


# --------------------------------------------------------------------------
# Errors: fixed, client-safe text.
# --------------------------------------------------------------------------

class ProposalJobError(Exception):
    status = 500
    code = "proposal_job_error"
    message = "The request could not be processed."

    def __init__(self) -> None:
        super().__init__(self.message)


class ProposalQueueError(ProposalJobError):
    status, code = 503, "proposal_queue_unavailable"
    message = "Query generation is temporarily unavailable. Try again shortly."


class ProposalNotFoundError(ProposalJobError):
    """Unknown, expired, cancelled or somebody else's."""

    status, code = 404, "proposal_not_found"
    message = "This request is no longer available. Ask the question again."


class ProposalNotReadyError(ProposalJobError):
    status, code = 409, "proposal_not_ready"
    message = "The query is still being generated."


class ProposalLimitError(ProposalJobError):
    status, code = 429, "too_many_questions"
    message = (f"You already have {config.MAX_UNFINISHED_JOBS_PER_SESSION} questions being answered. "
               "Wait for one to finish, or cancel one, then try again.")


class ProposalGenerationError(Exception):
    """The job failed. `code` is the reason; app/api/errors.py has the text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@contextlib.contextmanager
def _redis_errors():
    try:
        yield
    except RedisError as exc:
        logger.error("Redis request failed: %s", type(exc).__name__)  # the text may name the host
        raise ProposalQueueError() from None


# --------------------------------------------------------------------------
# Jobs
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class CompletedJob:
    question: str
    limit: int
    proposal: SqlProposal


def _key(task_id: str) -> str:
    return f"querymind:proposal:{task_id}"


def _now(redis) -> float:
    """Redis's clock, so the API and every worker agree on a job's age."""
    seconds, microseconds = redis.time()
    return seconds + microseconds / 1_000_000


def _state(job: dict[str, str], now: float) -> str | None:
    """The job's state, counting one that ran out of time as failed.
    None if there is no such job."""
    state = job.get("state")
    allowed = _TIME_ALLOWED.get(state)
    if allowed is not None and now - float(job["since"]) > allowed:
        return FAILED
    return state


class ProposalJobs:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis  # must be created with decode_responses=True

    # ---------------------------------------------------------------- API side

    def create(self, *, session_id: uuid.UUID, question: str, limit: int) -> str:
        """The task id of a new pending job, or ProposalLimitError if the
        session has too many unfinished ones. The caller must queue it."""
        task_id = str(uuid.uuid4())
        session_key = f"querymind:proposal-session:{session_id}"

        def add_job(pipe):
            now = _now(pipe)
            unfinished = [
                other for other in pipe.smembers(session_key)
                # Not itself: redis-py runs this again if the reply to EXEC was lost.
                if other != task_id and _state(pipe.hgetall(_key(other)), now) in (PENDING, PROCESSING)
            ]
            if len(unfinished) >= config.MAX_UNFINISHED_JOBS_PER_SESSION:
                raise ProposalLimitError()
            pipe.multi()
            pipe.hset(_key(task_id), mapping={
                "session_id": str(session_id), "question": question, "limit": limit,
                "state": PENDING, "since": now,
            })
            pipe.expire(_key(task_id), config.PROPOSAL_JOB_TTL_SECONDS)
            pipe.delete(session_key)
            pipe.sadd(session_key, task_id, *unfinished)
            pipe.expire(session_key, config.PROPOSAL_JOB_TTL_SECONDS)
            return task_id

        with _redis_errors():
            # WATCHes session_key: of two simultaneous submissions one starts
            # over and counts the other, so together they cannot pass the limit.
            return self._redis.transaction(add_job, session_key, value_from_callable=True)

    def state(self, task_id: str, *, session_id: uuid.UUID) -> str:
        return self._owned(task_id, session_id)[1]

    def result(self, task_id: str, *, session_id: uuid.UUID) -> CompletedJob:
        """The finished job, or ProposalGenerationError if it failed. Reads
        only: a claim that went wrong half-way can be repeated until the record
        expires. (That this never yields two approvals is up to PostgreSQL:
        QueryWorkflow.claim.)"""
        job, state = self._owned(task_id, session_id)
        if state in (PENDING, PROCESSING):
            raise ProposalNotReadyError()
        if state == FAILED:
            raise ProposalGenerationError(job.get("error", TIMEOUT_CODE))
        try:
            proposal = SqlProposal.model_validate_json(job["proposal"])
        except ValidationError:
            raise ProposalGenerationError("malformed_proposal") from None
        return CompletedJob(job["question"], int(job["limit"]), proposal)

    def discard(self, task_id: str, *, session_id: uuid.UUID) -> None:
        """Cancel. A job still queued will not run; the answer of one already
        running is thrown away. Does nothing if there is no such job."""
        with contextlib.suppress(ProposalNotFoundError):
            self._owned(task_id, session_id)
            with _redis_errors():
                self._redis.delete(_key(task_id))

    def _owned(self, task_id: str, session_id: uuid.UUID) -> tuple[dict[str, str], str]:
        with _redis_errors():
            job, now = self._redis.hgetall(_key(task_id)), _now(self._redis)
        if job.get("session_id") != str(session_id):
            raise ProposalNotFoundError()
        return job, _state(job, now)

    # ---------------------------------------------------------------- worker side

    def start(self, task_id: str) -> str | None:
        """The question to answer, or None if this job must not run: cancelled,
        out of time, or already started."""
        job = self._advance(task_id, PENDING, {"state": PROCESSING})
        return job and job["question"]

    def complete(self, task_id: str, proposal: SqlProposal) -> bool:
        return self._advance(task_id, PROCESSING, {"state": COMPLETED, "proposal": proposal.model_dump_json()}) is not None

    def fail(self, task_id: str, code: str) -> bool:
        return self._advance(task_id, PROCESSING, {"state": FAILED, "error": code}) is not None

    def _advance(self, task_id: str, expected: str, changes: dict[str, str]) -> dict[str, str] | None:
        """Apply `changes` if the job is in the `expected` state, atomically.
        Never recreates a job that was cancelled in the meantime."""
        key = _key(task_id)

        def advance(pipe):
            job, now = pipe.hgetall(key), _now(pipe)
            if _state(job, now) != expected:
                return None
            pipe.multi()
            pipe.hset(key, mapping={**changes, "since": now})
            pipe.expire(key, config.PROPOSAL_JOB_TTL_SECONDS)
            return job

        with _redis_errors():
            return self._redis.transaction(advance, key, value_from_callable=True)


@functools.cache
def get_redis() -> Redis:
    """One client (connection pool) per process, created on first use."""
    return Redis.from_url(
        config.redis_url(),
        decode_responses=True,
        socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
        socket_timeout=REDIS_TIMEOUT_SECONDS,
        retry=Retry(NoBackoff(), 1),  # once: replaces a pooled connection Redis has closed
    )


def get_proposal_jobs() -> ProposalJobs:
    return ProposalJobs(get_redis())
