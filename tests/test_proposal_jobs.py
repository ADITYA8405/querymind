"""Background generation without the web layer: the job record, the task and
the Celery and Compose configuration. No database, Redis server or worker."""

import json
import re
import uuid
from pathlib import Path

import pytest
import yaml
from celery.exceptions import SoftTimeLimitExceeded
from redis.client import Pipeline
from redis.exceptions import WatchError

from app.ai import gemini_provider
from app.api.errors import _GENERATION
from app.core import config
from app.schemas.sql_proposal import SqlProposal
from app.services import proposal_jobs
from app.services.proposal_jobs import (
    ProposalGenerationError,
    ProposalJobs,
    ProposalLimitError,
    ProposalQueueError,
)
from app.services.question_service import MalformedProposalError, QuestionService
from app.worker import tasks
from app.worker.celery_app import celery_app
from tests.conftest import missing_service
from tests.gemini_fakes import FakeProvider, ready_proposal

ROOT = Path(__file__).resolve().parents[1]
SESSION = uuid.uuid4()
PROPOSAL = SqlProposal(**ready_proposal("SELECT 1"))


@pytest.fixture
def jobs(fake_redis):
    return ProposalJobs(fake_redis)


def new_job(jobs, question="Top customers?"):
    return jobs.create(session_id=SESSION, question=question, limit=10)


def make_older(fake_redis, task_id, seconds):
    fake_redis.hincrbyfloat(f"querymind:proposal:{task_id}", "since", -seconds)


# ------------------------------------------------------------ job record


def test_a_job_starts_only_once(jobs):
    task_id = new_job(jobs)
    assert jobs.start(task_id) == "Top customers?"
    assert jobs.start(task_id) is None  # the same message delivered again
    jobs.complete(task_id, PROPOSAL)
    assert jobs.start(task_id) is None
    assert jobs.start(str(uuid.uuid4())) is None


def test_worker_that_died_is_reported_as_a_timeout(jobs, fake_redis):
    task_id = new_job(jobs)
    jobs.start(task_id)
    assert jobs.state(task_id, session_id=SESSION) == "processing"
    make_older(fake_redis, task_id, config.GENERATION_HARD_LIMIT_SECONDS + 1)

    assert jobs.state(task_id, session_id=SESSION) == "failed"
    assert jobs.complete(task_id, PROPOSAL) is False  # failed stays failed
    with pytest.raises(ProposalGenerationError) as info:
        jobs.result(task_id, session_id=SESSION)
    assert info.value.code == "generation_timeout"


def test_cancelling_a_running_job_drops_its_answer(jobs, fake_redis):
    task_id = new_job(jobs)
    jobs.start(task_id)
    jobs.discard(task_id, session_id=SESSION)
    assert jobs.complete(task_id, PROPOSAL) is False
    assert jobs.fail(task_id, "model_error") is False
    assert fake_redis.keys("querymind:proposal:*") == []  # not brought back by the worker


def test_lost_reply_while_creating_a_job_still_creates_it(jobs, fake_redis, monkeypatch):
    # Redis ran the transaction, but the connection broke before it could say so:
    # redis-py reports that as a WatchError and runs create()'s function again.
    execute, lost = Pipeline.execute, []

    def execute_and_lose_the_first_reply(self, *args, **kwargs):
        result = execute(self, *args, **kwargs)
        if not lost:
            lost.append(True)
            raise WatchError()
        return result

    monkeypatch.setattr(Pipeline, "execute", execute_and_lose_the_first_reply)
    task_id = new_job(jobs)
    assert fake_redis.keys("querymind:proposal:*") == [f"querymind:proposal:{task_id}"]
    assert jobs.start(task_id) == "Top customers?"


def _expire(jobs, fake_redis, task_id):
    fake_redis.delete(f"querymind:proposal:{task_id}")


def _run_out_of_time(jobs, fake_redis, task_id):
    make_older(fake_redis, task_id, config.GENERATION_QUEUE_LIMIT_SECONDS + 1)


@pytest.mark.parametrize("end", [
    lambda jobs, fake_redis, task_id: jobs.complete(task_id, PROPOSAL),
    lambda jobs, fake_redis, task_id: jobs.fail(task_id, "model_error"),
    lambda jobs, fake_redis, task_id: jobs.discard(task_id, session_id=SESSION),
    _run_out_of_time,
    _expire,
], ids=["completed", "failed", "cancelled", "out of time", "expired"])
def test_a_job_counts_towards_the_limit_only_until_it_ends(jobs, fake_redis, end):
    running, *_ = [new_job(jobs) for _ in range(config.MAX_UNFINISHED_JOBS_PER_SESSION)]
    jobs.start(running)  # being answered counts as well as waiting
    with pytest.raises(ProposalLimitError):
        new_job(jobs)
    jobs.create(session_id=uuid.uuid4(), question="Someone else's", limit=10)

    end(jobs, fake_redis, running)
    new_job(jobs)
    with pytest.raises(ProposalLimitError):
        new_job(jobs)


def test_one_session_at_its_limit_cannot_time_out_the_next_question():
    # The next question starts after this many rounds of calls, each at most the soft limit long.
    command = yaml.safe_load((ROOT / "compose.prod.yaml").read_text())["services"]["worker"]["command"]
    [concurrency] = [int(arg.partition("=")[2]) for arg in command if arg.startswith("--concurrency=")]
    rounds = config.MAX_UNFINISHED_JOBS_PER_SESSION // concurrency
    assert rounds * config.GENERATION_SOFT_LIMIT_SECONDS < config.GENERATION_QUEUE_LIMIT_SECONDS


def test_unreadable_answer_is_a_malformed_proposal(jobs, fake_redis):
    task_id = new_job(jobs)
    jobs.start(task_id)
    jobs.complete(task_id, PROPOSAL)
    fake_redis.hset(f"querymind:proposal:{task_id}", "proposal", '{"status": "ready"}')
    with pytest.raises(ProposalGenerationError) as info:
        jobs.result(task_id, session_id=SESSION)
    assert info.value.code == "malformed_proposal"


def test_redis_failure_becomes_a_safe_error_everywhere(jobs, fake_redis):
    fake_redis.connection_pool.connection_kwargs["server"].connected = False
    task_id = str(uuid.uuid4())
    for call in (lambda: new_job(jobs), lambda: jobs.start(task_id), lambda: jobs.complete(task_id, PROPOSAL),
                 lambda: jobs.state(task_id, session_id=SESSION), lambda: jobs.result(task_id, session_id=SESSION),
                 lambda: jobs.discard(task_id, session_id=SESSION)):
        with pytest.raises(ProposalQueueError, match="temporarily unavailable"):
            call()


# ------------------------------------------------------------ the task


@pytest.mark.parametrize(("error", "code"), [
    (SoftTimeLimitExceeded(), "generation_timeout"),
    (gemini_provider.GeminiTimeoutError("detail-xyz"), "model_timeout"),
    (RuntimeError("detail-xyz"), "model_error"),
])
def test_every_failure_is_stored_as_a_code_only(jobs, fake_redis, caplog, error, code):
    task_id = new_job(jobs, "secret question?")
    tasks.run_generation(task_id, jobs, QuestionService(provider=FakeProvider(error)))

    assert fake_redis.hget(f"querymind:proposal:{task_id}", "error") == code
    assert "detail-xyz" not in str(fake_redis.hgetall(f"querymind:proposal:{task_id}"))
    assert "detail-xyz" not in caplog.text and "secret question" not in caplog.text
    with pytest.raises(ProposalGenerationError):
        jobs.result(task_id, session_id=SESSION)


def test_every_failure_code_has_a_response():
    classes = [c for c in vars(gemini_provider).values()
               if isinstance(c, type) and issubclass(c, gemini_provider.GeminiError)]
    codes = {c.code for c in classes} | {MalformedProposalError.code, proposal_jobs.TIMEOUT_CODE}
    assert len(classes) >= 8 and codes == set(_GENERATION)


def test_task_reads_the_question_from_the_job(jobs, monkeypatch):
    provider = FakeProvider(ready_proposal("SELECT 1"))
    monkeypatch.setattr(tasks, "get_proposal_jobs", lambda: jobs)
    monkeypatch.setattr(tasks, "get_question_service", lambda: QuestionService(provider=provider))
    task_id = new_job(jobs)

    tasks.generate_proposal(task_id)

    assert "Top customers?" in provider.calls[0]["prompt"]
    assert jobs.result(task_id, session_id=SESSION).proposal == PROPOSAL


def test_the_message_is_the_task_id_and_nothing_else(monkeypatch):
    sent = []
    monkeypatch.setattr(tasks.generate_proposal, "apply_async", lambda **kwargs: sent.append(kwargs))
    tasks.enqueue_generation("some-id")
    assert sent == [{"args": ["some-id"], "task_id": "some-id"}]


# ------------------------------------------------------------ configuration


def test_missing_service_skips_locally_but_fails_in_ci(monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    with pytest.raises(pytest.skip.Exception):
        missing_service("no Redis")
    monkeypatch.setenv("CI", "true")
    with pytest.raises(pytest.fail.Exception, match="Required in CI.*no Redis"):
        missing_service("no Redis")


def test_celery_configuration():
    conf = celery_app.conf
    assert conf.broker_url == config.redis_url()
    assert conf.result_backend is None and conf.task_ignore_result is True
    assert (conf.task_serializer, list(conf.accept_content)) == ("json", ["json"])  # never pickle
    assert conf.task_acks_late is False and conf.worker_prefetch_multiplier == 1
    # The only background task: nothing that validates, approves or executes SQL.
    assert [name for name in celery_app.tasks if not name.startswith("celery.")] == ["querymind.generate_proposal"]


def test_each_time_limit_leaves_room_for_the_one_before():
    conf = celery_app.conf
    assert gemini_provider.DEFAULT_TIMEOUT_SECONDS < conf.task_soft_time_limit < conf.task_time_limit
    server_limit = config.GENERATION_QUEUE_LIMIT_SECONDS + conf.task_time_limit
    assert server_limit < config.PROPOSAL_JOB_TTL_SECONDS
    browser_limit = re.search(r"MAX_WAIT_MS = ([\d_]+)", (ROOT / "app/static/js/api.js").read_text())
    assert int(browser_limit[1]) > server_limit * 1000


def test_celery_is_installed_with_its_redis_extra():
    # Kombu's Redis transport needs a package only the extra declares. pytest
    # happens to install it too, so without the extra only production breaks.
    assert re.search(r"^celery\[redis\]==", (ROOT / "requirements.txt").read_text(), re.M)


def test_redis_url_escapes_the_password(monkeypatch):
    monkeypatch.setattr(config, "REDIS_PASSWORD", None)
    assert "@" not in config.redis_url()
    monkeypatch.setattr(config, "REDIS_PASSWORD", "p@ss:/?#%")
    assert config.redis_url().startswith("redis://:p%40ss%3A%2F%3F%23%25@")


def test_production_worker_and_redis_are_isolated():
    services = yaml.safe_load((ROOT / "compose.prod.yaml").read_text())
    networks, services = services["networks"], services["services"]
    worker, redis, app = services["worker"], services["redis"], services["app"]

    assert set(worker["environment"]) == {
        "REDIS_HOST", "REDIS_PORT", "REDIS_PASSWORD", "GEMINI_API_KEY", "GEMINI_MODEL"}
    assert "backend" not in worker["networks"]  # no route to PostgreSQL
    assert "GEMINI_API_KEY" not in app["environment"]  # only the worker calls Gemini
    assert "ports" not in redis and redis["networks"] == ["queue"] and networks["queue"] == {"internal": True}
    assert "ports" not in worker
    assert worker["image"] == app["image"]  # one release: they share the job format
    assert "requirepass" in json.dumps(redis["command"])
    grace = int(worker["stop_grace_period"].removesuffix("s"))
    assert grace > config.GENERATION_HARD_LIMIT_SECONDS
