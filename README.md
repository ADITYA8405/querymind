# QueryMind

Ask questions about a retail database in plain English. QueryMind has Gemini propose a SQL
query, validates it, shows it to you, and runs **only the exact query you approve**, as a
read-only database role.

FastAPI · PostgreSQL 18 · SQLAlchemy 2 · Alembic · Celery · Redis · Google Gemini (`google-genai`) · SQLGlot ·
Bootstrap 5 and vanilla JavaScript (no build step).

## Screenshots

**Review step:** QueryMind explains the proposed SQL and waits for your approval.

![QueryMind review step: the proposed SQL waiting for approval](docs/screenshots/review-sql.png)

**Results:** the approved query's rows, with a chart drawn from them.

<img src="docs/screenshots/results.png" width="640" alt="QueryMind results table and pie chart">

## How it works

```
Browser (/ui)              FastAPI                                  Redis           Celery worker
─────────────              ───────                                  ─────           ─────────────
question ──POST /queries/proposals──► stores a job, queues its id ──► queue ───────► reads the question
          ◄── 202 + task id                                          job record ◄── Gemini → SQL proposal
"done?" ──GET /queries/proposals/<id>──► pending | processing | completed | failed

                                                                    PostgreSQL
                                                                    ──────────
claim ────POST …/<id>/claim─────────► reads the finished job
                                      SQLGlot validator (one SELECT,
                                      known tables only, LIMIT enforced) ──► approval record
          ◄── SQL + explanation + signed, single-use approval token
"Run" ────POST /queries/executions──► approval checked (owner, expiry,  ──► querymind_readonly:
                                      not yet used) and consumed            read-only transaction,
          ◄── rows                                                          timeouts, row cap
```

**Background generation.** A Gemini call takes seconds and can take 30, so a Celery worker makes it
while the browser polls. Only that call runs in the background. Validation, approval and execution
stay in the API.
- **A task id is not a credential.** A job belongs to the sign-in session that submitted it; anyone
  else gets the same 404 as for an id that does not exist.
- **The queue message is the task id only.** The question and the proposed SQL are in a Redis record
  that expires after 5 minutes. Approval tokens, cookies and CSRF tokens never reach Redis.
- **At most one Gemini call per job,** even if a message is delivered twice or a worker crashes. Jobs
  that wait or run for more than 45 seconds are reported as failed, and the user can try again.
- **Every submission is its own job.** The same question in two tabs is two jobs, so one tab cannot
  cancel or collect the other's, and a retry never attaches to a job that was not queued.
- **A claim can be repeated.** The approval's primary key is the task id, so claiming again after a
  database error or a lost response returns the same approval, never a second one, and Gemini is not
  asked again. A used approval stays used.
- **Three unfinished questions per session.** A fourth answers 429 until one finishes or is cancelled,
  so one session cannot fill the shared queue.
- **The worker is not trusted.** It has no database access in production, and its SQL is validated by
  the API like any other.

**Security model**
- **Three database roles**, created by the scripts in `scripts/` (each script's header documents
  exactly what it grants):
  | Role | Used by | Can do |
  |---|---|---|
  | `querymind_owner` | Alembic, seeding, account commands | owns the schema |
  | `querymind_app` | the running app | approvals, sessions and sign-in records only; no business data |
  | `querymind_readonly` | approved queries | `SELECT` on the six business tables; nothing in `querymind_internal` |
- **Connection checks:** every connection checks the role it actually runs as, and refuses
  superusers, roles with role memberships, and object owners where those don't belong. The query
  role is re-checked before every query.
- **Accounts** are created only by an operator command; there is no public registration.
  - Passwords are hashed with Argon2id.
  - Sessions are HttpOnly, SameSite=Strict cookies, ending after 30 min idle or 8 h at most.
  - Requests that change anything need a CSRF token and the configured `Origin`.
  - Repeated sign-in failures are throttled.
- **Model output is untrusted.** Generated SQL is validated, row-limited and shown to you before
  anything runs. The explanation is shown as text, never as HTML.
- **API docs** (`/docs`) are off unless `QUERYMIND_ENABLE_DOCS=true`.

**Layout:**

| Path | Contents |
|---|---|
| `app/main.py` | the FastAPI application |
| `app/api/routes` | HTTP endpoints |
| `app/auth` | sign-in, sessions, and the account command `manage.py` |
| `app/services` | the validator, the approval and query workflow, and the executor |
| `app/ai` | Gemini |
| `app/worker` | the Celery application and its one task |
| `app/database` | engines, role guard, seed data |
| `app/models` | the six business tables and the internal tables |
| `app/static` | the browser interface |
| `migrations/` | Alembic |
| `scripts/` | role SQL |
| `tests/` | pytest and Node tests |

## Prerequisites

- Python 3.13
- Docker with Compose v2, for PostgreSQL 18 and Redis 8
- Node.js 22 or newer, for the JavaScript tests only
- A Gemini API key from Google AI Studio, for asking questions; everything else works without it

## Local development

### 1. Install and configure

```sh
python3.13 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env        # then edit .env; never commit it
```

Fill in every value in `.env`; the comments there explain each one. Two need random values; generate
each with `python -c "import secrets; print(secrets.token_urlsafe(48))"`:
- `QUERY_APPROVAL_SECRET`;
- `QUERYMIND_AUTH_SECRET`, which must be different from `QUERY_APPROVAL_SECRET`.

`DB_USER`/`DB_PASSWORD` is the PostgreSQL administrator of the development container. Keep the three
role names at their defaults: `querymind_owner`, `querymind_app`, `querymind_readonly`.

### 2. Start PostgreSQL and Redis

```sh
docker compose up -d        # docker-compose.yml: PostgreSQL on 127.0.0.1:5433, Redis on 127.0.0.1:6380
```

### 3. Roles, migrations, sample data

Run the role scripts as the administrator, in this order. Set each role's password interactively,
using the same values as in `.env`.

```sh
docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < scripts/owner_role.sql
docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
#   \password querymind_owner

alembic upgrade head                 # connects as OWNER_DB_USER; review first with: alembic upgrade head --sql

docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < scripts/app_role.sql
docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < scripts/readonly_role.sql
docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
#   \password querymind_app
#   \password querymind_readonly

python -m app.database.seed          # optional demo data, as the owner role
```

The seed command inserts a fixed synthetic dataset of 1,496 rows: 100 customers, 30 products,
300 orders, 641 order items, 300 payments and 125 reviews. It works in one transaction and only
into empty tables. It never deletes or updates anything, reports "already seeded" when run again,
and refuses a database that holds other data.

Re-run `app_role.sql` and `readonly_role.sql` after any migration that creates or recreates tables.

### 4. Create an account and run

```sh
python -m app.auth.manage create-user you@example.com   # asks for the password (15-256 characters)
uvicorn app.main:app --reload --port 8000
```

In a second terminal, start the worker that generates the SQL. Restart it after changing code; it
does not reload by itself.

```sh
source .venv/bin/activate
celery -A app.worker.celery_app worker --loglevel=INFO --concurrency=2
```

Without Redis, everything works except asking new questions. Without a worker, a question fails
after 45 seconds with "Generating the query took too long".

Open http://127.0.0.1:8000/login. The address must match `QUERYMIND_PUBLIC_ORIGIN` in `.env`. Other
account commands: `set-password`, `disable`, `enable`, `revoke-sessions`, `show`, `purge-expired`
(`python -m app.auth.manage --help`).

## Tests

```sh
python -m pytest -W error            # needs the development PostgreSQL running (step 2)
node --test "tests/js/*.test.mjs"    # or: npm test
```

The Python tests never use the development database:
- they create a separate `<DB_NAME>_test` database with the administrator credentials, plus
  throwaway roles, and drop them afterwards;
- they refuse to run if the test database could be the development one;
- real Gemini calls are blocked.

They need no Redis or worker, and never use the development Redis: an in-process fake stands in.
`tests/test_celery_integration.py` runs a real worker, kills and freezes it in the middle of a call
and empties its Redis. It is skipped unless `TEST_REDIS_PORT` names a throwaway Redis:

```sh
docker run -d --rm --name querymind-test-redis -p 127.0.0.1:56379:6379 redis:8-alpine
TEST_REDIS_PORT=56379 python -m pytest -W error tests/test_celery_integration.py
docker stop querymind-test-redis
```

CI (`.github/workflows/ci.yml`) runs everything against throwaway PostgreSQL 18 and Redis 8 services
with dummy credentials. There (`CI=true`) a test whose service is missing fails instead of being
skipped. CI also builds the production image and starts the production stack with it. To do the same
locally, next to anything already running (needs Docker; removes everything it creates):

```sh
bash scripts/check_production_image.sh
```

To keep the tests off your development server entirely, run them the same way locally, against a
throwaway container (removed on stop) with dummy credentials. Variables set on the command line take
precedence over `.env`:

```sh
docker run -d --rm --name querymind-test-pg -p 127.0.0.1:55432:5432 \
  -e POSTGRES_USER=querymind_ci_admin -e POSTGRES_PASSWORD=ci-only-throwaway-password \
  -e POSTGRES_DB=querymind_ci postgres:18-alpine
DB_HOST=127.0.0.1 DB_PORT=55432 DB_NAME=querymind_ci DB_USER=querymind_ci_admin \
  DB_PASSWORD=ci-only-throwaway-password python -m pytest -W error -q
docker stop querymind-test-pg
```

Some `.gitignore` checks in `tests/test_database_config.py` run only inside a Git checkout and are
skipped elsewhere.

## Dependencies

`requirements.txt` lists what QueryMind uses directly. `constraints.txt` pins everything else that
those packages bring along. `requirements.txt` refers to it, so development, CI and the image all
install the same versions. CI fails if an installed package is not pinned.

To change one package, edit its version in both files and run
`pip install -r requirements-dev.txt`. If it needs a newer version of something else, pip names it.

To update every indirect package, in a new virtual environment so that nothing else ends up in the list:

```sh
python3.13 -m venv /tmp/querymind-lock
: > constraints.txt
/tmp/querymind-lock/bin/pip install -r requirements-dev.txt
/tmp/querymind-lock/bin/pip freeze > constraints.txt
```

Then review the diff, and run the tests and `scripts/check_production_image.sh`. It names any package
that only the Linux image needs; add those lines by hand.

## Production-style containers

`compose.prod.yaml` runs the app image, a Celery worker from the same image, and its own PostgreSQL
and Redis. Unlike the development setup:
- PostgreSQL and Redis publish no port, and Redis requires a password;
- the app is published on `127.0.0.1:8080` over plain HTTP, with no TLS yet;
- settings come from `.env.production`;
- migrations, role setup, seeding and accounts are explicit operator steps.

See **[DEPLOYMENT.md](DEPLOYMENT.md)**.

## Never commit

These are git-ignored and excluded from the Docker build context:
- `.env` and `.env.production`;
- `backups/` and database dumps;
- `.venv`;
- caches.

## License

MIT. See [LICENSE](LICENSE).
