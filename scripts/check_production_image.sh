#!/usr/bin/env bash
# Builds the production image and starts compose.prod.yaml with it, to catch what
# the test suites cannot: a package missing from the image, a build, Compose or
# health check that no longer works, a secret given to the wrong container.
#
#   bash scripts/check_production_image.sh
#
# CI runs it. It is also safe next to a running production stack: it has its own
# Compose project, image tag and port, random passwords and no .env file, and it
# removes everything at the end. It never calls Gemini.
set -euo pipefail
cd "$(dirname "$0")/.."

PROJECT=querymind-image-check
random() { python3 -c 'import secrets; print(secrets.token_urlsafe(48))'; }

# Exported variables win over --env-file, so nothing from the caller's shell is used.
export QUERYMIND_TAG=image-check QUERYMIND_HTTP_PORT="${CHECK_PORT:-18099}"
export QUERYMIND_PUBLIC_ORIGIN="http://127.0.0.1:$QUERYMIND_HTTP_PORT" SESSION_COOKIE_SECURE=false
export DB_NAME=querymind DB_USER=querymind_admin
export OWNER_DB_USER=querymind_owner APP_DB_USER=querymind_app QUERY_DB_USER=querymind_readonly
DB_PASSWORD=$(random) APP_DB_PASSWORD=$(random) QUERY_DB_PASSWORD=$(random) REDIS_PASSWORD=$(random)
QUERY_APPROVAL_SECRET=$(random) QUERYMIND_AUTH_SECRET=$(random) GEMINI_API_KEY=not-a-key
export DB_PASSWORD APP_DB_PASSWORD QUERY_DB_PASSWORD REDIS_PASSWORD
export QUERY_APPROVAL_SECRET QUERYMIND_AUTH_SECRET GEMINI_API_KEY

compose() { docker compose -p "$PROJECT" -f compose.prod.yaml --env-file /dev/null "$@"; }
fail() { echo "FAILED: $*" >&2; exit 1; }
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then compose ps --all; compose logs --tail 40 app worker redis; fi
  compose down --volumes >/dev/null 2>&1 || true
  docker image rm "querymind:$QUERYMIND_TAG" >/dev/null 2>&1 || true
  exit "$status"
}
trap cleanup EXIT

echo "== Build"
compose build app

echo "== Packages: complete, and all pinned"
docker run --rm "querymind:$QUERYMIND_TAG" pip check 2>/dev/null
unpinned=$(docker run --rm "querymind:$QUERYMIND_TAG" pip freeze 2>/dev/null | grep -vxFf constraints.txt || true)
[ -z "$unpinned" ] || fail "not pinned in constraints.txt: $unpinned"

echo "== Imports: the app, the worker and its Redis transport"
docker run --rm "querymind:$QUERYMIND_TAG" python -c 'import app.main, app.worker.tasks, kombu.transport.redis' \
  || fail "the image cannot start the app or the worker"

echo "== Start: PostgreSQL, Redis, app and worker all become healthy"
compose up -d --wait --wait-timeout 180 app worker
curl -fsS "$QUERYMIND_PUBLIC_ORIGIN/login" | grep -q QueryMind || fail "the sign-in page is not served"

echo "== Secrets: each container has only its own"
names() { compose exec -T "$1" env | cut -d= -f1; }
extra=$(names worker | grep -E '^(DB_|APP_DB_|OWNER_DB_|QUERY_|QUERYMIND_|SESSION_)' || true)
[ -z "$extra" ] || fail "the worker must not have: $extra"
if names app | grep -E '^(GEMINI_API_KEY|DB_PASSWORD|OWNER_DB_PASSWORD)$'; then fail "the app must not have the variable above"; fi

echo "== Network: the worker cannot reach PostgreSQL, not even by address"
db_address=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$(compose ps -q db)")
connect='import socket, sys; socket.create_connection((sys.argv[1], 5432), 3)'
compose exec -T app python -c "$connect" "$db_address" || fail "the app cannot reach PostgreSQL"
if compose exec -T worker python -c "$connect" "$db_address" 2>/dev/null; then fail "the worker can reach PostgreSQL"; fi

echo "== Queue: a message from the app reaches the worker's task"
# An id without a job record: the task looks it up in Redis, finds nothing and stops before Gemini.
compose exec -T app python -c 'from app.worker.tasks import enqueue_generation; enqueue_generation("image-check")'
for _ in $(seq 20); do
  if compose logs worker | grep -q "Proposal image-check skipped"; then echo "== OK"; exit 0; fi
  sleep 1
done
fail "the worker did not run the task"
