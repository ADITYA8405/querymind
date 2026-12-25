"""A real Celery worker process and a real Redis, with Gemini played by a local
HTTP server that the worker's real SDK talks to.

Needs a throwaway Redis named by TEST_REDIS_PORT (never the development one):

    docker run -d --rm --name querymind-test-redis -p 127.0.0.1:56379:6379 redis:8-alpine
    TEST_REDIS_PORT=56379 python -m pytest tests/test_celery_integration.py
"""

import base64
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.core import config
from app.services.proposal_jobs import (
    ProposalGenerationError,
    ProposalJobs,
    ProposalLimitError,
    ProposalNotFoundError,
    get_redis,
)
from app.worker.celery_app import celery_app
from app.worker.tasks import enqueue_generation, generate_proposal
from tests.conftest import TEST_REDIS_PORT, missing_service
from tests.gemini_fakes import FAKE_API_KEY, gemini_error, gemini_json, ready_proposal

ROOT = Path(__file__).resolve().parents[1]


class FakeGemini(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.questions = []
        self.release = threading.Event()  # questions containing "wait" are held until this is set

    def handle_error(self, request, client_address):
        pass  # the worker process that asked was killed by a test


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        prompt = body["contents"][0]["parts"][0]["text"]
        question = prompt.split("<<<QUESTION\n")[1].split("\nQUESTION>>>")[0]
        self.server.questions.append(question)
        if question.startswith("wait"):
            self.server.release.wait(30)
        busy = question.startswith("rate limited")
        answer = gemini_error(429, "RESOURCE_EXHAUSTED", "busy") if busy else gemini_json(ready_proposal("SELECT 1"))
        self.send_response(answer.status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(answer.content)))
        self.end_headers()
        self.wfile.write(answer.content)

    def log_message(self, *args):
        pass


class Worker:
    """The real command, started as in production: prefork pool, two processes."""

    def __init__(self, gemini, log_path):
        self.log_path = log_path
        self.log_path.touch()
        self.env = {**os.environ, "GEMINI_API_KEY": FAKE_API_KEY,
                    "GOOGLE_GEMINI_BASE_URL": f"http://127.0.0.1:{gemini.server_port}"}

    def log(self):
        return self.log_path.read_text()

    def start(self):
        already = self.log().count(" ready.")
        with self.log_path.open("a") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "celery", "-A", "app.worker.celery_app", "worker", "--loglevel=INFO",
                 "--concurrency=2"], cwd=ROOT, env=self.env, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True)
        wait_until(lambda: self.log().count(" ready.") > already or self.process.poll() is not None)
        assert self.process.poll() is None, self.log()

    def kill(self):
        """The whole worker at once, as when its container or host dies."""
        os.killpg(self.process.pid, signal.SIGKILL)
        self.process.wait(timeout=30)

    def signal_process_running(self, task_id, signum):
        """Only the pool process that runs this task."""
        [active] = celery_app.control.inspect(timeout=10, limit=1).active().values()
        [pid] = [task["worker_pid"] for task in active if task["id"] == task_id]
        os.kill(pid, signum)

    def stop(self):
        self.process.terminate()
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.kill()
            raise


@pytest.fixture(scope="module")
def gemini_server():
    server = FakeGemini()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.release.set()
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="module")
def running_worker(gemini_server, tmp_path_factory):
    if TEST_REDIS_PORT is None:
        missing_service("TEST_REDIS_PORT is not set: it must name a throwaway Redis (see the top of this file)")
    worker = Worker(gemini_server, tmp_path_factory.mktemp("worker") / "worker.log")
    try:
        worker.start()
        yield worker
    finally:  # never leave a worker behind: it would take the next run's jobs
        gemini_server.release.set()
        worker.stop()


@pytest.fixture
def gemini(gemini_server):
    gemini_server.release.clear()
    yield gemini_server
    gemini_server.release.set()


@pytest.fixture
def worker(running_worker, gemini):
    return running_worker


def wait_until(condition, seconds=30):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


@dataclass(frozen=True)
class Job:
    """One submitted question, of a session of its own."""

    task_id: str
    session_id: uuid.UUID
    question: str

    def state(self):
        return ProposalJobs(get_redis()).state(self.task_id, session_id=self.session_id)

    def result(self):
        return ProposalJobs(get_redis()).result(self.task_id, session_id=self.session_id)

    def cancel(self):
        ProposalJobs(get_redis()).discard(self.task_id, session_id=self.session_id)

    def run_out_of_time(self):
        """Instead of waiting for the real 45 seconds."""
        get_redis().hincrbyfloat(f"querymind:proposal:{self.task_id}", "since", -config.GENERATION_HARD_LIMIT_SECONDS)


def create(question):
    question, session_id = f"{question} {uuid.uuid4()}", uuid.uuid4()
    task_id = ProposalJobs(get_redis()).create(session_id=session_id, question=question, limit=10)
    return Job(task_id, session_id, question)


def submit(question):
    job = create(question)
    enqueue_generation(job.task_id)
    return job


def assert_a_new_question_is_answered():
    job = submit("Top products?")
    wait_until(lambda: job.state() == "completed")
    assert job.result().proposal.sql == "SELECT 1"


# ------------------------------------------------------------ normal operation


def test_worker_generates_a_proposal_that_can_be_read_again(worker):
    job = submit("Top customers?")
    wait_until(lambda: job.state() in ("completed", "failed"))
    assert job.result().proposal.sql == job.result().proposal.sql == "SELECT 1"
    assert job.task_id in worker.log() and "Top customers?" not in worker.log() and FAKE_API_KEY not in worker.log()


def test_gemini_failure_reaches_the_api_as_a_code(worker):
    job = submit("rate limited")
    wait_until(lambda: job.state() in ("completed", "failed"))
    with pytest.raises(ProposalGenerationError) as info:
        job.result()
    assert info.value.code == "model_rate_limited"


def test_simultaneous_submissions_cannot_pass_the_session_limit(worker):
    session_id, barrier, results = uuid.uuid4(), threading.Barrier(12), []

    def attempt():
        barrier.wait()
        try:
            results.append(ProposalJobs(get_redis()).create(session_id=session_id, question="same?", limit=10))
        except ProposalLimitError:
            results.append("refused")

    threads = [threading.Thread(target=attempt) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    created = [result for result in results if result != "refused"]
    assert len(results) == 12 and len(set(created)) == len(created) == config.MAX_UNFINISHED_JOBS_PER_SESSION


def test_queued_job_holds_only_its_id_and_can_be_cancelled(worker, gemini):
    running = [submit("wait") for _ in range(2)]  # both worker processes are busy
    for job in running:
        wait_until(lambda: job.state() == "processing")
    waiting = [submit(f"behind-{i}") for i in range(4)]
    assert all(job.state() == "pending" for job in waiting)

    messages = [json.loads(m) for m in get_redis().lrange("proposals", 0, -1)]
    assert messages  # some may already be reserved by the worker
    for message in messages:
        args, kwargs, _ = json.loads(base64.b64decode(message["body"]))
        assert args == [message["headers"]["id"]] and args[0] in [job.task_id for job in waiting] and kwargs == {}
        assert "behind-" not in json.dumps(message)

    for job in waiting:
        job.cancel()
    gemini.release.set()
    assert_a_new_question_is_answered()
    for job in running:
        wait_until(lambda: job.state() == "completed")
    assert not [q for q in gemini.questions if q.startswith("behind-")]  # never sent to Gemini


# ------------------------------------------------------------ failures
# Only the waiting for the 45-second deadline is shortened (run_out_of_time).


def test_soft_time_limit_ends_a_call_that_takes_too_long(worker, gemini):
    job = create("wait for the soft limit")
    generate_proposal.apply_async(args=[job.task_id], task_id=job.task_id, soft_time_limit=1)
    wait_until(lambda: job.state() == "failed")
    with pytest.raises(ProposalGenerationError) as info:
        job.result()
    assert info.value.code == "generation_timeout"
    assert_a_new_question_is_answered()


@pytest.mark.parametrize("death", ["process killed", "process frozen", "whole worker killed"])
def test_a_job_whose_worker_died_fails_and_is_never_repeated(worker, gemini, death):
    job = create("wait for a worker that dies")
    limits = {"soft_time_limit": 8, "time_limit": 9} if death == "process frozen" else {}
    generate_proposal.apply_async(args=[job.task_id], task_id=job.task_id, **limits)
    wait_until(lambda: job.question in gemini.questions)  # in the middle of the call

    if death == "process killed":  # as the out-of-memory killer would
        worker.signal_process_running(job.task_id, signal.SIGKILL)
    elif death == "process frozen":  # it cannot react to the soft limit, so the hard limit kills it
        worker.signal_process_running(job.task_id, signal.SIGSTOP)
        wait_until(lambda: f"Hard time limit (9s) exceeded for querymind.generate_proposal[{job.task_id}]" in worker.log())
    else:
        worker.kill()
        worker.start()

    gemini.release.set()
    for _ in range(3):  # enough to reach both processes: the worker has recovered
        assert_a_new_question_is_answered()
    assert gemini.questions.count(job.question) == 1
    assert job.state() == "processing"  # nobody is left to say otherwise ...
    job.run_out_of_time()
    assert job.state() == "failed"  # ... so its deadline does
    with pytest.raises(ProposalGenerationError) as info:
        job.result()
    assert info.value.code == "generation_timeout"


def test_worker_recovers_when_redis_restarts_empty(worker, gemini):
    job = submit("wait for Redis")
    wait_until(lambda: job.question in gemini.questions)

    # What clients see of a restart: Redis keeps nothing on disk, and every connection breaks.
    redis = get_redis()
    redis.delete("proposals", "unacked", "unacked_index", *redis.scan_iter("querymind:*"), *redis.scan_iter("_kombu*"))
    for kind in ("normal", "pubsub"):
        redis.execute_command("CLIENT", "KILL", "TYPE", kind, "SKIPME", "yes")

    gemini.release.set()
    wait_until(lambda: f"Proposal {job.task_id} dropped" in worker.log())
    with pytest.raises(ProposalNotFoundError):  # the late answer does not bring the job back
        job.state()
    assert_a_new_question_is_answered()
