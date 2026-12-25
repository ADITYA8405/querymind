"""The Celery application: configuration only (the task is in tasks.py).

Run a worker with:

    celery -A app.worker.celery_app worker --loglevel=INFO --concurrency=2

Redis is the message broker. There is no result backend: what the browser
needs is kept in the job record (app/services/proposal_jobs.py).

A worker needs only the Redis settings and the Gemini key. It has no use for
the database, the approval secret or the sign-in secret, and in
compose.prod.yaml it does not receive them.
"""

from celery import Celery

from app.core import config

celery_app = Celery("querymind", broker=config.redis_url(), include=["app.worker.tasks"])

celery_app.conf.update(
    task_default_queue="proposals",
    task_ignore_result=True,
    # JSON only: a message can never carry pickled Python objects.
    task_serializer="json",
    accept_content=["json"],
    # Enforced by the default (prefork) pool: the soft limit raises inside the
    # task, the hard limit kills its process, which is then replaced.
    task_soft_time_limit=config.GENERATION_SOFT_LIMIT_SECONDS,
    task_time_limit=config.GENERATION_HARD_LIMIT_SECONDS,
    # Messages are acknowledged before the task runs, so a crash never repeats
    # a Gemini call; each process reserves one message at a time.
    task_acks_late=False,
    worker_prefetch_multiplier=1,
    # A worker keeps trying to reach Redis; the API gives up quickly instead,
    # so a request is answered with an error rather than left hanging.
    broker_connection_retry_on_startup=True,
    task_publish_retry=False,
    broker_transport_options={"socket_connect_timeout": 2, "socket_timeout": 5},
)
