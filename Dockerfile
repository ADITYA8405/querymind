# syntax=docker/dockerfile:1
#
# QueryMind production image. See DEPLOYMENT.md.
#
# Contains only the application code, the Alembic migrations and the pinned
# runtime dependencies. No .env, credentials, secrets, backups, tests or
# development tooling: all configuration comes from environment variables at
# run time. The container never runs migrations or creates accounts on its own.

ARG PYTHON_IMAGE=python:3.13-slim

# ---- build: install the pinned dependencies into a virtual environment ----
FROM ${PYTHON_IMAGE} AS build

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN python -m venv /opt/venv
COPY requirements.txt /tmp/requirements.txt
# Wheels only: no compilers in the image, and no package builds from source.
RUN /opt/venv/bin/pip install --only-binary=:all: -r /tmp/requirements.txt

# ---- runtime ----
FROM ${PYTHON_IMAGE} AS runtime

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Dedicated unprivileged user with no home directory and no login shell.
RUN groupadd --system --gid 10001 querymind \
 && useradd --system --uid 10001 --gid querymind --no-create-home \
      --home-dir /nonexistent --shell /usr/sbin/nologin querymind

COPY --from=build /opt/venv /opt/venv

WORKDIR /app
# Owned by root and not writable by the runtime user.
COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app

USER querymind:querymind

EXPOSE 8000

# Liveness only: /health/live answers without touching the database and
# without requiring the configured Host header.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=4).status == 200 else 1)"]

# Uvicorn handles SIGTERM: it stops accepting connections, lets in-flight
# requests finish for up to --timeout-graceful-shutdown seconds, then exits.
STOPSIGNAL SIGTERM

# One worker (one process). Connection budget, per worker x workers:
#   querymind_app       pool 5 + overflow 5 = 10 of CONNECTION LIMIT 20
#   querymind_readonly  pool 2 + overflow 0 =  2 of CONNECTION LIMIT 5
# leaving headroom for a replacement process and stale connections. Two
# workers would use exactly 20 of 20: do not raise --workers without
# redesigning the pools and role limits together.
CMD ["uvicorn", "app.main:app", \
     "--host", "0.0.0.0", "--port", "8000", \
     "--workers", "1", \
     "--timeout-graceful-shutdown", "20", \
     "--no-server-header"]
