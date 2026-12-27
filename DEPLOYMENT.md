# Running QueryMind in containers

There are two Compose files. Do not mix them up.

| | `docker-compose.yml` (development) | `compose.prod.yaml` (production-style) |
|---|---|---|
| Services | PostgreSQL and Redis; the app and the worker run from `.venv` | PostgreSQL, Redis, and the app and worker from one image |
| Database port | published on `127.0.0.1:5433` | **not published**; private network only |
| Redis port | published on `127.0.0.1:6380`, no password | **not published**; private network and password |
| Settings | `.env` | an explicit file, e.g. `.env.production` |
| Project / declared volume | default (directory name) / `querymind_postgres_data` | `querymind-prod` / `querymind_prod_pgdata` |

Compose prefixes each declared volume with the project name. The production database therefore lives
in the Docker volume **`querymind-prod_querymind_prod_pgdata`**, which `docker volume ls` shows.

The production stack serves **plain HTTP** on `127.0.0.1:8080` (`QUERYMIND_HTTP_PORT`). TLS is
**not** configured here; put a TLS-terminating reverse proxy in front of it before exposing it.

Nothing in the stack runs migrations, role scripts or account creation on its own. Those are the
explicit operator steps below.

## 1. Settings file

Create `.env.production` next to `compose.prod.yaml`. It is git-ignored and excluded from the image,
and must be readable only by you (`chmod 600`). Use new values, not the development ones. Put
names and values in the file only; never on a command line.

Required:
- `DB_NAME`: the database. PostgreSQL creates it on first start, and the app connects to it.
- `DB_USER`: the PostgreSQL administrator (superuser), created on first start. The app also
  receives this name, but not the password, only so it can refuse to run as this role. It must differ
  from all three role names below.
- `DB_PASSWORD`: the administrator's password. Used by the `db` service only; the app never
  receives it.
- `OWNER_DB_USER`, `APP_DB_USER`, `QUERY_DB_USER`: **fixed values**, see below.
- `APP_DB_PASSWORD`, `QUERY_DB_PASSWORD`, `GEMINI_API_KEY`, `QUERY_APPROVAL_SECRET`,
  `QUERYMIND_PUBLIC_ORIGIN`, `QUERYMIND_AUTH_SECRET`.
- `REDIS_PASSWORD`: shared by Redis, the app and the worker. Any random value, e.g. from
  `python -c "import secrets; print(secrets.token_urlsafe(32))"`. **An `.env.production` from before
  the worker was added needs this new line**; without it every `qm` command stops with
  `set REDIS_PASSWORD`.

`DB_NAME`, `DB_USER` and `DB_PASSWORD` take effect only when PostgreSQL first starts with an empty
volume. Changing them later does not rename the database or change the administrator's password.

**Role names are fixed.** The role scripts in section 2 create these exact roles, because they are
run without `-v` options. `.env.production` must contain exactly:

```sh
OWNER_DB_USER=querymind_owner
APP_DB_USER=querymind_app
QUERY_DB_USER=querymind_readonly
```

Any other value makes the app or the owner commands sign in as a role that does not exist.
`DB_USER` must be none of these three: the scripts refuse to set up a role that is the current user
or the database owner, and the app refuses a runtime or query role with the administrator's name.

Optional: `GEMINI_MODEL`, `MAX_RESULT_ROWS`, `QUERY_STATEMENT_TIMEOUT_MS`, `QUERY_WORK_MEM_KB`,
`QUERY_TEMP_FILE_LIMIT_KB`, `QUERY_APPROVAL_TTL_SECONDS`, `SESSION_COOKIE_SECURE` (default `true`),
`SESSION_IDLE_MINUTES`, `SESSION_ABSOLUTE_HOURS`, `QUERYMIND_HTTP_PORT` (default `8080`),
`QUERYMIND_TAG` (the image's tag, default `prod`; see section 4).

Fixed by the Compose file, so they are ignored in this file:
- `DB_HOST`/`DB_PORT`: the `db` service; `REDIS_HOST`/`REDIS_PORT`: the `redis` service;
- the runtime pool size, 5 + 5 (one worker);
- `QUERYMIND_ENABLE_DOCS`: always `false`.

`OWNER_DB_PASSWORD` must **not** be in this file. The running app never receives it; you pass it
to the one-off owner commands only, as shown below.

`QUERYMIND_PUBLIC_ORIGIN` must be the origin browsers will use, e.g. `https://querymind.example.com`
behind the proxy. To try the stack on this machine without TLS, use `http://127.0.0.1:8080` with
`SESSION_COOKIE_SECURE=false`; that pair is accepted only for loopback origins.

Every command below uses this alias (works in bash and zsh):

```sh
alias qm="docker compose -f compose.prod.yaml --env-file .env.production"
```

Run it from the directory that holds `compose.prod.yaml`: the `--env-file` path is relative to the
current directory. Without `--env-file`, Compose would read the development `.env`.

**Exported shell variables override `.env.production`.** When filling in `${...}` references,
Compose prefers a variable exported in your shell over the same name in the `--env-file` file. A
shell that still has, say, a development `DB_PASSWORD` or `APP_DB_USER` exported would silently
put development values into the production stack.

Run production commands from a new terminal that has not loaded any development settings. Before
the first `qm` command, check that none of the stack's variables are exported. This prints names
only, never values:

```sh
env | cut -d= -f1 | grep -E '^(DB_|APP_DB_|OWNER_DB_USER$|QUERY_|GEMINI_|QUERYMIND_|SESSION_|REDIS_|MAX_RESULT_ROWS$)'
```

It should print nothing; `unset` any name it lists. `OWNER_DB_PASSWORD` is the one exception: you
export it on purpose for the owner commands below. Compose never substitutes it, so it cannot
override anything.

## 2. Build and first start

```sh
qm build
qm up -d db                      # PostgreSQL only; wait until healthy:
qm ps
```

**Roles**, as the administrator, inside the `db` container. These steps are the same as in
development (see each script's header):

```sh
qm exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < scripts/owner_role.sql
qm exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
#   \password querymind_owner          (interactive; then \q)
```

**Migrations**, run manually as the owner role. Review the SQL first; offline mode needs no
credentials:

```sh
qm run --rm --no-deps -T app alembic upgrade head --sql | less     # -T: no TTY, clean piped output

read -rs OWNER_DB_PASSWORD && export OWNER_DB_PASSWORD     # typed, not echoed
qm run --rm --no-deps -e OWNER_DB_PASSWORD app alembic upgrade head
qm run --rm --no-deps -e OWNER_DB_PASSWORD app alembic current    # expect b7d2e4a91c3f (head)
```

`-e OWNER_DB_PASSWORD`, with no `=value`, copies the value from your shell, so it never appears on
the command line. Alembic connects as `OWNER_DB_USER` and refuses superusers, the database owner and
any role with elevated attributes or memberships.

**Runtime and read-only roles**, after the migrations:

```sh
qm exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < scripts/app_role.sql
qm exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < scripts/readonly_role.sql
qm exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
#   \password querymind_app
#   \password querymind_readonly         (same values as APP_/QUERY_DB_PASSWORD)
```

**Start the app and the worker.** They wait until PostgreSQL and Redis report healthy.

```sh
qm up -d app worker
qm ps                            # both should become "healthy"
```

**First operator account**, inside the running app container. You are asked for the password twice
and it is never echoed:

```sh
qm exec -e OWNER_DB_PASSWORD app python -m app.auth.manage create-user you@example.com
unset OWNER_DB_PASSWORD
```

The other account commands (`set-password`, `disable`, `show`, `purge-expired`, …) work the same
way. See `app/auth/manage.py`. Schedule `purge-expired` daily from the host, with
`qm exec -T -e OWNER_DB_PASSWORD app python -m app.auth.manage purge-expired`.

**Optional demo data**, as the owner role, after migrations. This loads the fixed 1,496-row
synthetic retail dataset:

```sh
qm exec -T -e OWNER_DB_PASSWORD app python -m app.database.seed
```

The command:
- writes in one transaction, and only into empty business tables;
- never deletes or updates anything;
- prints "already seeded" if the dataset is present;
- refuses a database that holds other data.

It prints the target database and host first, which should be `db:5432`. Nothing else loads data.

**Verify the stack.** Row counts, read-only, as the administrator inside the `db` container. Expect
100, 30, 300, 641, 300 and 125 after seeding:

```sh
qm exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT 'customers', count(*) FROM customers UNION ALL SELECT 'products', count(*) FROM products
UNION ALL SELECT 'orders', count(*) FROM orders UNION ALL SELECT 'order_items', count(*) FROM order_items
UNION ALL SELECT 'payments', count(*) FROM payments UNION ALL SELECT 'reviews', count(*) FROM reviews;
SQL
```

Then sign in at `QUERYMIND_PUBLIC_ORIGIN` + `/login` (e.g. http://127.0.0.1:8080/login), ask a
question, check the proposed SQL and run it.

## 3. Logs, status, stopping

```sh
qm ps
qm logs -f app worker            # or: qm logs --tail 200 db
qm stop                          # stop; containers and data are kept
qm down                          # remove containers and network; the database volume is kept
```

**Never run `qm down -v`.** It deletes the Docker volume `querymind-prod_querymind_prod_pgdata`
(declared as `querymind_prod_pgdata`), that is, the database.

## 4. Deploying a new version

The app and the worker run from one image and share the format of the jobs in Redis, so always
replace them together. The image is built on this machine: there is no registry to pull from.

1. **Name the release.** In `.env.production`, set `QUERYMIND_TAG` to a new value, such as the date.
   Write down the old value (`prod` if the line is missing): the old image stays under that tag, and
   you need it to roll back.

   ```sh
   QUERYMIND_TAG=2026-12-26
   ```

2. **Build.** This does not affect the running containers.

   ```sh
   qm build
   ```

3. **Compare the database with the new image.** If both commands show the same revision, there is
   nothing to migrate: go to step 5.

   ```sh
   read -rs OWNER_DB_PASSWORD && export OWNER_DB_PASSWORD     # typed, not echoed
   qm run --rm --no-deps -e OWNER_DB_PASSWORD app alembic current    # the database
   qm run --rm --no-deps app alembic heads                           # the new image
   ```

4. **Migrate,** only if they differ. Read each new migration's docstring first.
   1. Take a backup, and check that the file is not empty:

      ```sh
      mkdir -p backups && chmod 700 backups
      qm exec -T db sh -c 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > backups/before-2026-12-26.dump
      ls -l backups
      ```

   2. Stop the app: `qm stop app`. The migration sets no lock timeout, so nothing should hold locks
      while it runs.
   3. Review and apply as in section 2 (`--sql`, then
      `qm run --rm --no-deps -e OWNER_DB_PASSWORD app alembic upgrade head`).
   4. Re-run `scripts/app_role.sql` and `scripts/readonly_role.sql`. A recreated table has no grants,
      and the app fails closed without them.

5. **Replace both containers.** Not `qm start` or `qm restart`: those keep the old image. The worker
   first finishes its running calls (45 seconds at most); the app is away for a few seconds.
   Accounts, sign-ins and approvals are in PostgreSQL and survive.

   ```sh
   qm up -d app worker
   unset OWNER_DB_PASSWORD
   ```

6. **Verify.** Both must be `healthy` and show the new tag. Then sign in, ask a question and run it:
   that covers what the health checks do not (roles, migrations, the Gemini key).

   ```sh
   qm ps
   qm logs --tail 50 app worker
   ```

### Rolling back

Without a migration in step 4: set `QUERYMIND_TAG` back to the old value and run
`qm up -d app worker`. Nothing is built, because the old image is still there. (Check with
`docker image ls querymind`. A second build under the same tag replaces the first, so give every
release its own.)

With a migration, the old code may not work with the new schema, and changing the tag does not change
the database back. Prefer to fix the problem in a new release. Otherwise read the migration's docstring
before using its downgrade: that can delete data. `b7d2e4a91c3f` deletes all approvals on upgrade, and
its downgrade deletes all accounts and sessions. The last resort is the backup from step 4, which
loses everything written since.

## Container details

- **Image:** `python:3.13-slim` with the pinned `requirements.txt` and `constraints.txt` in
  `/opt/venv`, wheels only.
  It contains only `app/`, `migrations/` and `alembic.ini`, all root-owned and read-only.
- **User:** runs as the unprivileged user `querymind` (uid 10001).
- **Server:** `uvicorn app.main:app --workers 1 --timeout-graceful-shutdown 20`, on port 8000.
- **Shutdown:** on SIGTERM, Uvicorn finishes in-flight requests for up to 20 s; Compose waits 30 s
  before killing. `init: true` forwards signals.
- **Connection budget** (one worker; role limits are set by the role scripts and unchanged):

  | Role | Workers | Pool + overflow per worker | Maximum used | Role limit | Headroom |
  |---|---|---|---|---|---|
  | `querymind_app` | 1 | 5 + 5 | 10 | 20 | 10 |
  | `querymind_readonly` | 1 | 2 + 0 | 2 | 5 | 3 |
  | `querymind_owner` | one-off commands only | unpooled, closed after each command | — | 3 | — |

  Two workers would use all 20 `querymind_app` connections. Do not raise the worker count or pool
  sizes without redesigning the pools and role limits together.
- **Worker:** the same image, running
  `celery -A app.worker.celery_app worker --concurrency=2`: at most two Gemini calls at a time. It
  receives the Redis settings and the Gemini key only: no database, approval or sign-in settings. The
  app no longer receives the Gemini key. On `qm stop`, the worker finishes running tasks first (45 s
  at most; Compose waits 60 s).
- **Redis:** memory only, 64 MB, nothing on disk. If it restarts, questions being generated and
  answers not yet collected are lost, and users ask again; accounts, sessions and approvals are in
  PostgreSQL.
- **Redis as a dependency:** asking a question needs it; signing in and running an approved query do
  not.
  - `qm up` starts the app and the worker only once Redis is healthy. A deployment with a broken Redis
    therefore stops with `dependency failed to start` instead of looking healthy. In an update the old
    app container is already gone by then, so the app stays down until you repair Redis or use the
    last command below.
  - Once they run, losing Redis stops neither. New questions answer 503, the worker reconnects by
    itself, and no restart is needed.
  - After a reboot, Docker restarts the containers in any order. That is fine for the same reason.
  - To run the app while Redis cannot be repaired: `qm up -d --no-deps app`.
- **Hardening** (app, worker and Redis): read-only root filesystem (tmpfs only), all Linux
  capabilities dropped, `no-new-privileges`.
- **Networks:** two internal networks without an outbound route. PostgreSQL is on `backend`, with the
  app; Redis is on `queue`, with the app and the worker, so the worker cannot reach PostgreSQL. The
  app and the worker are also on `egress`, for the published port and the Gemini API respectively.
- **Health:**
  - the app's check is `GET /health/live`, which is liveness only: it does not touch the
    database, so "healthy" does not mean the roles and migrations are in place;
  - `/health/database` needs a signed-in user;
  - the worker's check is a Celery ping through Redis; the Redis check is an authenticated `PING`;
  - the PostgreSQL check is `pg_isready`.
