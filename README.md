# TRACE

A developer intelligence platform. TRACE ingests raw developer activity from
GitHub, normalizes it into deterministic events, persists it asynchronously
into PostgreSQL, and serves an aggregated developer profile — including a
coarse technical-domain profile — through a FastAPI backend.

**TRACE is at v0.3.** This milestone delivers a real, runnable, end-to-end
application:

```
GitHub API → activity ingestion → asynchronous processing → PostgreSQL → developer profile API → React SPA
```

It includes a React single-page frontend, GitHub OAuth sign-in with
server-side sessions, and explainable deterministic domain inference
(TRACE Intelligence V1).

It does **not** yet implement the full product vision (temporal knowledge
graph, ML skill/domain classifier, recommendations and webhooks are future
work). See [Limitations & future work](#current-limitations--future-work).

---

## What TRACE does

1. You trigger ingestion for a GitHub username.
2. A background worker fetches the user's repositories, language breakdowns,
   and recent activity events from the GitHub REST API.
3. The data is normalized into a provider-agnostic internal format.
4. It is persisted **idempotently** into PostgreSQL — re-running ingestion for
   the same developer never creates duplicate rows.
5. Repositories are classified into coarse technical domains using a
   deterministic baseline (language + topics + name/description keywords).
6. A developer profile endpoint answers queries like *"what does TRACE know
   about this developer?"* by reading the persisted data.

Profiles are private to the signed-in user who synced them. Visitors who have
not connected GitHub see one built-in **demo profile** (`demo.developer`). It is
fictional and labelled as a demo, but its sample data goes through the same
ingestion and inference code as a real account (`app/services/demo.py`).

## Architecture

The backend follows a layered, dependency-consistent structure:

```
                 ┌──────────────────────────────┐
   POST /api/v1/sync ──► create SyncJob row      │
                 │              │                │
                 │              └─► enqueue job id│
                 └──────────────────────────────┘
                                   │ asyncio.Queue
                                   ▼
              ┌──────────────────────────────────────┐
              │  background worker (in-process)       │
              │  GitHubClient ──► GitHubActivitySvc   │
              │        │            │                 │
              │        ▼            ▼                 │
              │   normalizers (user/repo/event)       │
              │        │                              │
              │        ▼                              │
              │   IngestionService (idempotent upsert)│
              │        │                              │
              │        ▼                              │
              │   PostgreSQL (PostgreSQL: source of   │
              │   truth)  sync_jobs, developers,      │
              │   repositories, github_events         │
              └──────────────────────────────────────┘
                                   │
                                   ▼
              GET /api/v1/developers/{username}  ──► ProfileService
```

Layers:

- **API / Application** — FastAPI routers in `app/api/`, Pydantic schemas in
  `app/schemas.py`, dependencies in `app/deps.py`.
- **Service layer** — business logic in `app/services/` (`github_activity`,
  `ingestion`, `jobs`, `profiles`, `domains`).
- **Ingestion** — `app/github.py` (GitHub REST client), `app/normalizers.py`,
  `app/services/ingestion.py`.
- **Background processing** — `app/services/jobs.py`. An in-process
  `asyncio` task pool on a bounded `asyncio.Queue`. **No Celery / Redis** in
  v0.3 — this keeps the system trivially runnable locally while still enabling
  true async ingestion.
- **Persistence** — SQLAlchemy 2.0 (async) + psycopg3 over PostgreSQL.

### Router → Service → Repository style

Routers validate input and serialize responses; services hold business logic;
database access is isolated in the service layer using SQLAlchemy sessions. A
dedicated repository layer is intentionally small in v0.3 rather than adding
conceptual overhead.

## Technology stack

| Concern          | Technology                                    |
|------------------|-----------------------------------------------|
| Language         | Python 3.13                                    |
| API framework    | FastAPI, Pydantic v2                           |
| Database         | PostgreSQL 16, SQLAlchemy 2 (async), psycopg3  |
| Async processing | Python `asyncio` in-process task pool          |
| HTTP client      | httpx (with MockTransport for tests)           |
| Tests            | pytest, pytest-asyncio                         |
| Linting          | ruff                                           |
| Frontend         | React 19, Vite 8, TypeScript 7                 |
| Infrastructure   | Docker Compose (optional local dev)            |

## Frontend (TRACE SPA)

The repository includes a single-page application built with **React 19 + Vite
8 + TypeScript** in `frontend/`. It is served by the FastAPI backend at `/`
when `frontend/dist` exists (the default on Render and in the Docker image).
The SPA uses **hash-based routing** (React Router `HashRouter`), so no server-
side fallback is required.

### Running the frontend locally

```bash
cd frontend
npm ci
npm run dev          # Vite dev server on http://localhost:5173
```

The Vite dev server proxies `/api`, `/auth`, and `/health` to the local
FastAPI backend (default `http://localhost:8000`). To test the full integration,
start the backend in another terminal:

```bash
# Terminal 1
python serve.py
# Terminal 2
cd frontend && npm run dev
```

Then open `http://localhost:5173`. The dev server hot-reloads TypeScript/JSX
changes. The production build is created with `npm run build` and placed in
`frontend/dist/`.

### Production serving

When the FastAPI app starts, it checks for `frontend/dist/`. If the directory
exists and `SERVE_SPA` is not explicitly `false`, the built assets are mounted
at `/` via `StaticFiles(html=True)`. This means:

- `GET /` → `index.html` (the SPA)
- `GET /assets/...` → hashed JS/CSS bundles
- `GET /api/...` → FastAPI routers (registered before the SPA mount, so they
  take precedence)
- `GET /health`, `GET /docs`, `GET /openapi.json` → FastAPI built-ins (also
  registered before the mount)
- All other paths → the SPA's hash router handles them client-side

This works for both the Docker image and Render (the `buildCommand` in
`render.yaml` runs `npm ci && npm run build` in the `frontend/` directory
before installing Python deps).

### Frontend structure

```
frontend/
  src/
    api.ts           # fetch helpers (the only module that calls the API)
    types.ts         # mirrors app/schemas.py response shapes
    lib/
      theme.tsx      # light/dark/system theme, persisted in localStorage
      session.tsx    # signed-in identity (GET /api/v1/me), logout
      workspace.tsx  # loads every profile the viewer may see
      derive.ts      # pure aggregations: repos, findings, activity, evidence source lookup
      methodology.ts # documented Intelligence V1 rules, for display only
      format.ts      # dates, numbers, labels
    components/      # shell, primitives, charts, insight + activity components
    pages/           # Overview, Repositories, RepositoryDetail, Developers,
                     # Developer (/me + /developers/:username), Activity,
                     # Insights, EvidenceExplorer, NotFound
    styles.css       # design tokens (both themes) + components, no CSS framework
  vite.config.ts     # dev proxy to http://localhost:8000
  tsconfig.json
```

## Project structure

```
trace/
  app/
    api/            FastAPI routers (health, auth, sync, developers, me)
    services/       github_activity, ingestion, jobs, profiles, domains,
                    oauth, sessions
    _loop.py        cross-platform asyncio event-loop policy (Windows)
    config.py       env-var configuration (pydantic-settings)
    database.py     async engine + session factory + Base
    deps.py         FastAPI dependencies
    errors.py       exceptions + exception handlers
    github.py       async GitHub REST client (rate-limit / 404 handling)
    main.py         app factory + uvicorn entry point
    models.py       SQLAlchemy ORM models
    normalizers.py  GitHub → unified event normalization
    schema_version.py  read-only check of the database's Alembic revision
    schemas.py      Pydantic request/response models
  migrations/       Alembic environment and revisions (owns the schema)
  frontend/         React 19 + Vite + TypeScript SPA
  docs/             architecture and design documents
  tests/            automated test suite (runs against real PostgreSQL)
  .github/workflows/ci.yml   CI (frontend build, ruff, pytest) + production release job
  Dockerfile                 multi-stage build (frontend + Python runtime)
  alembic.ini                Alembic configuration (URL comes from settings)
  docker-compose.yml         local PostgreSQL + backend (+ `migrate` tool)
  render.yaml                Render Blueprint (infrastructure as code)
  scripts/                   release tools: db_roles (runtime-role grants/audit), render_deploy
  serve.py                   launcher (applies event-loop policy, honors $PORT)
  requirements.txt / requirements-dev.txt
```

## Configuration (environment variables)

Copy `.env.example` to `.env` and adjust as needed. All values are read from
environment variables or a local `.env`.

| Variable                      | Default                                          | Purpose                              |
|-------------------------------|--------------------------------------------------|--------------------------------------|
| `DATABASE_URL`                | `postgresql+psycopg://trace:trace@localhost:5432/trace` | Async SQLAlchemy URL       |
| `GITHUB_TOKEN`                | *(empty)*                                        | Optional GitHub PAT (higher rate limit) |
| `GITHUB_API_URL`              | `https://api.github.com`                         | GitHub API base URL                  |
| `GITHUB_TIMEOUT_SECONDS`      | `15`                                             | HTTP timeout for GitHub calls        |
| `GITHUB_RETRIES`              | `2`                                              | Retries for 5xx, network errors and short `Retry-After` limits |
| `GITHUB_MAX_RETRY_WAIT_SECONDS` | `60`                                           | Longest `Retry-After` a sync waits; longer fails the job |
| `INGESTION_EVENTS_PER_PAGE`   | `30`                                             | Events fetched per request           |
| `INGESTION_EVENTS_MAX_PAGES`  | `3`                                              | Max event pages per sync             |
| `INGESTION_REPOS_PER_PAGE`    | `100`                                            | Repos fetched per request            |
| `INGESTION_REPOS_MAX_PAGES`   | `2`                                              | Max repo pages per sync              |
| `INGESTION_LANGUAGE_REPOS_LIMIT` | `10`                                          | Repos to enrich with language breakdown |
| `SYNC_WORKER_CONCURRENCY`     | `2`                                              | Background worker task count         |
| `SESSION_COOKIE_SECURE`       | `false`                                          | `Secure` flag on the session and OAuth state cookies; **must be `true` in production** (HTTPS). Keep `false` for local `http://` |
| `RENDER_GIT_COMMIT`           | *(set by Render)*                                | Deployed commit, reported by `/health` as `commit`; never set by hand |

Production/local credentials should be supplied via environment variables or
the container environment; secrets are never committed to the repository.

## Running the application

### Local full-stack dev (one command)

```bash
npm run dev
```

`predev` starts PostgreSQL (`docker compose up -d postgres`), then Vite (frontend
on `http://localhost:5173`) and the FastAPI backend (on `http://localhost:8000`)
run concurrently. The developer sync scripts require PostgreSQL to be reachable.

### With Docker (recommended)

```bash
docker compose up -d --build postgres   # start the database
docker compose run --rm migrate         # apply migrations (alembic upgrade head)
docker compose up --build               # start the backend
```

The API is on `http://localhost:8000`, docs at `http://localhost:8000/docs`.
The backend never creates tables: if migrations have not been applied,
`/health` returns 503 with `"schema_status": "missing"` (or `"outdated"`) and
the startup log says so. It re-checks every 15 seconds, so running `migrate`
afterwards is enough; no restart is needed. Run `migrate` again after pulling
new revisions. Other Alembic commands work the same way:

```bash
docker compose run --rm migrate python -m alembic current
docker compose run --rm migrate python -m alembic check
```

A compose database created before Alembic (the `pgdata` volume) must be
adopted once first; see [Adopting an existing database](#adopting-an-existing-database).

### Without Docker (local)

1. Ensure PostgreSQL is running and create the `trace` database/user (the
   compose file does this for you):
   ```sql
   CREATE USER trace WITH PASSWORD 'trace';
   CREATE DATABASE trace OWNER trace;
   ```
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Copy `.env.example` to `.env` and set `DATABASE_URL`.
4. Apply migrations and start the server:
   ```bash
   python -m alembic upgrade head   # or: npm run migrate
   python serve.py                  # starts uvicorn on 0.0.0.0:8000
   ```
   Alternatively `uvicorn app.main:app --port 8000` works directly on Linux.
   On Windows use `python serve.py`: uvicorn creates its event loop *before*
   importing the app, so the launcher applies the `SelectorEventLoop` policy
   first, which the async PostgreSQL drivers require.

## Database migrations

[Alembic](https://alembic.sqlalchemy.org/) is the only thing that creates or
changes the TRACE schema. The application never runs DDL. At startup it reads
the database's Alembic revision (read-only) and compares it with the newest
revision in `migrations/versions/`:

| `schema_status` | Meaning | `/health` |
|---|---|---|
| `current` | database is at the code's head revision | 200 |
| `pending` | not checked yet (e.g. database unreachable) | 200 if the database answers, else 503 |
| `missing` | no Alembic revision recorded | 503 |
| `outdated` | an older, known revision | 503 |
| `unrecognized` | a revision this code does not know (database is newer) | 503 |

The demo profile is only seeded once the schema is `current`. The revision
is checked when the process starts (and retried every 15 s until it is
`current`), not on every `/health` request, so `schema_status` describes the
database as that process found it. `/health` also reports `commit`, the
deployed Git commit (Render's `RENDER_GIT_COMMIT`; `null` elsewhere), so the
release can tell the newly deployed build from the instance it replaces.

Rules:

- Run `python -m alembic upgrade head` as a **separate step before** starting
  the application, never from inside it, as the role that owns the tables.
  The URL comes from `DATABASE_URL` (same normalization as the app); the
  target is logged without its password. In production this is the release
  workflow's job (see [Deploying to production](#deploying-to-production)).
- Concurrent `alembic upgrade` runs are safe: `migrations/env.py` holds a
  PostgreSQL advisory lock for the whole migration, so a second run waits
  (at most 5 minutes, then fails) and then finds nothing to do.
- Revisions `0001` (baseline), `0002` (reconciliation) and `0003` (sync
  coverage columns) cannot be downgraded; `alembic downgrade` below them raises an error instead of
  dropping data.

### Adopting an existing database

Databases created before Alembic (by the old startup code) have tables but no
`alembic_version`. Running `alembic upgrade head` on one fails on the first
`CREATE TABLE` and changes nothing. Adopt it **once**, by hand, as the role
that owns the tables:

```bash
python -m alembic stamp 0001     # record the baseline without running it
python -m alembic upgrade head   # 0002 reconciles the known drift, then 0003
python -m alembic check          # expect: No new upgrade operations detected.
```

`0002` inspects the catalog before every change and refuses (changing
nothing) if the database is not in a shape it recognises. Validate on a copy
first (for Neon: a branch of the production database). Do not stamp a
database whose shape you have not verified.

**Production is different**: any application version older than the Alembic
switch rebuilds the old schema shape on every start, so it must be unable to
run DDL *before* `0002` is applied. Follow the cutover in
[Deploying to production](#deploying-to-production), which adopts the
database only after that guarantee is in place.

## Deploying to production

Production uses **two database roles** and a release workflow that migrates
before it deploys.

| Role | Used by | Rights |
|---|---|---|
| owner (e.g. Neon's `neondb_owner`) | release workflow only (`alembic`, `scripts.db_roles`) | owns every table and sequence; the only role that can change the schema |
| `trace_app` (runtime) | the Render web service (`DATABASE_URL`) | `SELECT/INSERT/UPDATE/DELETE` on the application tables, `SELECT` on `alembic_version`, `USAGE` on sequences; owns nothing, member of no role, no `CREATE` anywhere |

The owner credential is **never** stored on Render: Render passes a service's
environment variables to its build as well as to the running app, so a
"build-only" secret is not possible there. Instead:

```
push to main
  -> CI: lint, typecheck, tests
  -> release job (GitHub environment "production", one run at a time):
       scripts.release_guard                    # still the head of main?
       scripts.db_roles audit --roles-only      # runtime role still restricted
       alembic upgrade head && alembic check    # owner credential, this step only
       scripts.db_roles grant && scripts.db_roles audit
       scripts.render_deploy --commit $GITHUB_SHA --require-head main
         -> still the head of main? (checked again right before triggering)
         -> Render deploys exactly that commit; the commit Render reports
            must match, then wait for "live"
         -> GET /health must return schema_status "current" and this commit
```

Release order: workflow runs on `main` queue in push order and are never
cancelled mid-release (other branches cancel superseded runs). On top of
that, a release only proceeds while its commit is the head of `main` on
GitHub, checked before migrating and again immediately before the Render
deploy is triggered, so a stale run or a re-run of an old one fails without
deploying older code. Temporary Render API failures (network errors, 429,
5xx) are retried, honouring `Retry-After`; other errors fail the release.

`render.yaml` sets `autoDeployTrigger: "off"`, so Render never deploys on its
own, and its build no longer runs migrations. Any failed step stops the
release: if the migration fails, it rolls back (one transaction) and nothing
is deployed.

**Never deploy before the migration** (a manual deploy, a deploy hook or a
dashboard rollback *forward* to an unmigrated commit). The application does
not start read-only. Against a database at an older revision it:

- keeps running: `/livez` returns 200, so Render keeps the instance and does
  not restart it;
- reports `/health` 503 with `schema_status: "outdated"` and logs the
  mismatch every 15 s; it never migrates and does not seed the demo profile;
- **starts the background worker and recovery sweep anyway**, and serves
  every API route;
- fails, with HTTP 500, every operation that reads or writes columns the
  migration adds. For `0003` (new `sync_jobs` columns) that is: starting a
  sync, viewing a developer profile or `/me/profile` (both read sync
  coverage) and GitHub sign-in (the callback queues a sync after storing the
  session, so the browser gets a 500 and no cookie). Routes that do not touch
  those columns keep working. Nothing is written in the new shape, so no data
  needs repair; re-run the release workflow to migrate and the errors stop.

That is why the release job migrates first and only then deploys. Because the
release job migrates *before* the new version replaces the old one, every
migration must keep working with the previous application version (expand
first, remove later). `tests/test_runtime_role.py` checks the current
data paths as `trace_app`.

### Configuration

GitHub, **Settings → Environments → `production`**. **Required:** under
*Deployment branches and tags*, choose *Selected branches and tags* and allow
only `main`. The workflow's own `if:` cannot protect the secrets: a pull
request from a branch of this repository runs that branch's copy of the
workflow, which could add a job using `environment: production`; only this
rule stops it receiving them. (Pull requests from forks never receive
secrets.) A required reviewer is optional. The workflow's `GITHUB_TOKEN` is
limited to `contents: read`.

| Name | Kind | Value |
|---|---|---|
| `MIGRATION_DATABASE_URL` | secret | owner role, Neon **direct** (non-pooler) host, `sslmode=require` |
| `RENDER_API_KEY` | secret | Render API key (prefer a deploy-only key) |
| `RENDER_SERVICE_ID` | variable | `srv-...` of the web service |
| `RENDER_SERVICE_URL` | variable | `https://<service>.onrender.com` |
| `RUNTIME_DB_ROLE` | variable | `trace_app` |

Render web service: `DATABASE_URL` = the `trace_app` connection string. Nothing
else database-related. Also `SESSION_COOKIE_SECURE=true` (in `render.yaml`;
on a service not synced from the Blueprint, set it in the dashboard). At
startup on Render (`RENDER=true`) the application logs a warning when it is
missing. Render sets `RENDER_GIT_COMMIT` itself.

`scripts.db_roles` (run with `DATABASE_URL` set to the owner credential):

- `grant` converges `trace_app` to exactly the rights above, including
  default privileges so tables created by later migrations (run as the owner)
  are usable at once, and removes write access to `alembic_version`.
- `audit` only reads the catalogs and fails on any deviation: role attributes,
  role memberships (inherited privileges), ownership of any object (including
  the schema and database), `CREATE` on the schema or database (also through
  `PUBLIC`), missing or extra table and sequence privileges, and default
  privileges.

### One-time cutover

Do these in order. Steps 1-5 change nothing for users; the old version keeps
running throughout.

1. **Read-only checks** (as the owner): `SELECT version();`, table and sequence
   owners (`pg_tables`, `pg_sequences`), role memberships (`pg_auth_members`).
   Every table and sequence must be owned by the role in today's
   `DATABASE_URL`; stop otherwise.
2. **Create the runtime role** with SQL (roles created in the Neon console
   are admin roles in `neon_superuser`; SQL-created roles are not):
   ```sql
   CREATE ROLE trace_app LOGIN PASSWORD '<generated>';
   ```
   then, with `DATABASE_URL` = owner and `RUNTIME_DB_ROLE=trace_app`:
   `python -m scripts.db_roles audit --roles-only`. (`grant` needs
   `alembic_version`, so it runs in step 7; until then grant the tables by
   hand: `GRANT USAGE ON SCHEMA public TO trace_app; GRANT SELECT, INSERT,
   UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO trace_app; GRANT USAGE,
   SELECT ON ALL SEQUENCES IN SCHEMA public TO trace_app;`.)
3. **Render dashboard**: set auto-deploy to **Off** now (do not rely on the
   Blueprint sync of the merge commit), then set `DATABASE_URL` to `trace_app`
   and manually deploy the commit that is live today (the old code).
4. **Verify the old code under `trace_app`**: its logs show the old schema
   bootstrap failing with `must be owner` and retrying, while pages, syncs
   and sign-in work, and the catalog is unchanged. This deploy is the oldest
   safe rollback target.
5. **Fence the owner credential**: reset the owner's password in the Neon
   console, then end any remaining owner sessions:
   ```sql
   SELECT pg_terminate_backend(pid) FROM pg_stat_activity
    WHERE usename = '<owner>' AND pid <> pg_backend_pid();
   ```
   Every older Render deploy now carries a dead password.
6. **GitHub**: create the `production` environment with the values above
   (`MIGRATION_DATABASE_URL` with the new password).
7. **Adopt**: with the owner credential, `python -m alembic stamp 0001` once.
   Safe now: nothing that can run DDL holds owner rights.
8. **Merge to `main`**. The release job runs `0002` and `0003`, `grant`, `audit`, deploys
   the commit and checks `/health`.
9. **Verify**: `alembic current` shows `0003 (head)`, `alembic check` is clean,
   `scripts.db_roles audit` passes, `/health` reports `schema_status:
   "current"`.

### Rollback

- **Application**: Render dashboard → Events → roll back to a deploy made
  after step 3. A rollback reuses that deploy's build and environment, so it
  never runs migrations; every such deploy connects as `trace_app` and cannot
  change the schema. Deploys from before step 3 carry the old owner password
  and cannot connect at all (database pages fail; nothing is changed). Roll
  forward with **Actions → CI → Run workflow** on `main`.
- **Schema**: `0001`, `0002` and `0003` are irreversible. Fix forward with a new
  revision, or restore a Neon branch / point in time.
- **Failed release**: a failed migration changed nothing; a failed deploy
  leaves the previous version serving on the migrated schema. Fix, then re-run
  the workflow (`upgrade head` is then a no-op). If the previous version restarts
  meanwhile, `/health` reports `unrecognized` (503) although it works: see
  [recovery for `0009`](docs/m2_10_code_signals.md#rollback-and-a-deploy-that-fails-after-migration-0009).

### Render notes

- The launcher honors `$PORT`/`$HOST` (Render's defaults), and plain
  `postgres://` database URLs are normalized to the `postgresql+psycopg://`
  driver automatically.
- `GET /livez` is the deploy health check (process up); `GET /health` also
  checks the database and schema revision (503 if either is not ready) and
  reports the deployed `commit`. The release waits until `/health` is 200,
  `schema_status: "current"` and `commit` names the commit it deployed (an
  abbreviated SHA counts). An answer without a `commit` field is the previous
  build and is waited out; `commit: null` (Render did not set
  `RENDER_GIT_COMMIT`) is accepted with a warning.
- Free Render services hibernate after ~15 minutes of inactivity; the first
  request after a wake-up is slower.
- Optional: add a GitHub Personal Access Token as `GITHUB_TOKEN` on the
  Render service to raise the GitHub API rate limit above 60 requests/hour.

## Running the tests

Tests run against a **real PostgreSQL** database (they exercise real
constraints and upserts) while using `httpx.MockTransport` so **no requests
reach GitHub**.

```bash
# One-time: create the test database
CREATE DATABASE trace_test OWNER trace;

pip install -r requirements-dev.txt
python -m pytest -v
```

> Use `python -m pytest` rather than the bare `pytest` command: the `app`
> package is a top-level source directory (not pip-installed), and `python -m`
> puts the repository root on `sys.path` so the test suite can import it.

Override the test DB with `TRACE_TEST_DATABASE_URL` if needed:

```bash
TRACE_TEST_DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/other_db python -m pytest -v
```

Lint with:

```bash
ruff check app tests
```

## GitHub ingestion flow

1. `POST /api/v1/sync {"username": "octocat"}` → creates a `queued`
   `sync_jobs` row and enqueues its id to the in-process worker queue.
2. A background worker picks up the job and calls `IngestionService.run()`.
3. `GitHubClient` fetches the user, their repositories, per-repo language
   breakdowns, and recent events.
4. `normalizers.py` converts each raw GitHub object into a normalized,
   provider-agnostic representation.
5. `IngestionService` upserts the developer and repositories, computes domain
   labels for each repository, and inserts events.
6. `GET /api/v1/sync/{job_id}` returns job status and counts; the job ends in
   `succeeded` or `failed`.
7. `GET /api/v1/developers/{username}` returns the aggregated profile built
   from the persisted data.

## Database structure (high level)

```
developers:      id (PK), github_id (UQ), username (UQ), profile fields,
                 follower/following/public_repo counts, created/updated_at
repositories:    id (PK), developer_id (FK→developers), github_id (UQ),
                 full_name (UQ), language, languages (JSONB), topics (JSONB),
                 domains (JSONB), star/fork/issue counts, timestamps
github_events:   id (PK), developer_id (FK→developers),
                 repository_id (FK→repositories, nullable), provider,
                 event_type, github_event_id, resource_id, occurred_at,
                 payload (JSONB), received_at
sync_jobs:       id (UUID PK), developer_username, status, counts,
                 error_message, timestamps
```

| Table | Purpose |
|-------|---------|
| `developers` | A developer/user synced from GitHub. |
| `repositories` | Repositories owned by a developer, with language, topics and inferred domains. |
| `github_events` | Normalized immutable activity events. |
| `sync_jobs` | Background ingestion job lifecycle + counters. |

## Idempotency strategy

Re-ingesting the same GitHub activity must never duplicate records, which the
README distinguishes explicitly because it is a core claim. TRACE achieves
this with:

1. **Unique constraints**:
   - `developers.username` (unique)
   - `repositories.github_id` (unique)
   - `github_events (developer_id, provider, github_event_id)` (composite unique
     key `uq_github_event_identity`)
2. **Upsert semantics** on insert:
   - Developers and repositories use `INSERT ... ON CONFLICT DO UPDATE`
     (`pg_insert().on_conflict_do_update`), so re-syncing refreshes metadata
     rather than inserting a duplicate.
   - Events use `INSERT ... ON CONFLICT DO NOTHING` keyed on the composite
     event identity, so a re-delivered event is simply skipped. Because the
     GitHub event id is stable across deliveries, this never creates a
     duplicate row.
3. **Single transaction**: each sync runs in one transaction, so a run is
   atomic — a failure rolls back cleanly.

A sync job records `events_fetched`, `events_persisted`, and
`events_duplicates` so a re-run that skips everything is observable and
testable.

## Developer profile / domain inference foundation

`GET /api/v1/developers/{username}` returns a profile assembled entirely from
PostgreSQL (never by calling GitHub at request time). It includes:

- `summary` — total repositories/events, aggregated **languages** (by repo
  count) and **domains** (aggregated per-repository domains), plus the
  explainable **`domain_signals`** inference result (see below), last
  activity, per-domain event volume and a 12-month activity trend.
- `repositories` — per-repo metadata, languages, topics, and inferred domains.
- `recent_activity` — the latest normalized events.

### Domain inference (TRACE Intelligence V1)

TRACE performs **deterministic and explainable domain inference**
(`app/services/domains.py::KeywordDomainInference`). All results are
recomputed from persisted repositories and event counts; nothing is fetched
from GitHub at read time and intelligence is not yet stored.

**One per-repository scorer, three outputs.** Every output below is built on
the same per-repository scorer (`_score_repository`), so the weights and caps
apply to all of them. The previous v0.4 weights (0.5 per keyword group, 0.3
activity, 2.0 per-repository cap) are **no longer used anywhere**.

| Output | Produced by | Minimum-evidence rule |
|---|---|---|
| `intelligence.domains` | `infer_developer_intelligence` (primary, shown in the UI) | yes |
| `summary.domain_signals` | `infer_developer_domains` (legacy shape) | no |
| `summary.domains`, `repositories[].domains` | `infer_repository_domains`, stored at ingestion time | no |

**Per-repository, per-domain intensity:**

- **Language:** byte share of each language × `1.0` (at most `1.0` per
  repository). When only the primary language is known it counts as a full
  share. At ingestion time (`infer_repository_domains`) every known language
  is weighted equally, because byte counts are not passed to that call.
- **Topics:** `0.50` per distinct domain keyword matched in a topic.
- **Repository name:** `0.25` per distinct domain keyword.
- **Description:** `0.20` per distinct domain keyword.
- **Deduplication:** a keyword already counted from a topic is not counted
  again from the name or description of the same repository.
- **Keyword cap:** topic + name + description evidence is capped at `0.80`
  per repository per domain.
- **Activity:** `0.20 × min(1, events / 50)` is added only when the domain
  already has evidence in that repository; activity alone never creates a
  domain.
- **Repository cap:** total intensity is capped at `1.50` per repository per
  domain.

**Demonstrated or inferred** (`intelligence`, `domain_signals`): metadata says
what a repository is about, not what the developer did there.

- A repository demonstrates a domain only with a recorded contribution of the
  developer's own: a push, pull request or stored commit. A **fork** needs at
  least 3 changed code files in at least 2 of their own commits; a push alone may
  only have brought it up to date. Its name and description are the upstream's
  words, so they count only beside a changed language of the same domain.
- A **general-purpose language** never demonstrates a domain by itself. It counts
  at most as much as the topics and keywords for the same domain, or in full
  beside a language written for that domain (e.g. CSS for frontend).
- When the developer's changed files are stored (deep sync), only the languages
  they changed count.
- Repositories sharing at least half of the developer's commits in the smaller
  one are **copies of one project** and count once.
- Any other domain is `inferred`: listed with its repositories and score `0`.

**Developer level:** repository intensities are summed per domain and
normalized as `score = min(1.0, raw / 3.0)` (rounded to 2 decimals in
`intelligence`, 3 in `domain_signals`).

- **Minimum-evidence rule** (`intelligence` only): a domain is kept only with
  language evidence, topic evidence, or at least 2 distinct keywords with raw
  intensity ≥ `0.40`. A lone name keyword (e.g. a repo called `my-data`) does
  not create a domain.
- **Strength** (`intelligence`): `strong` when score ≥ `0.70` and
  (≥ 2 repositories or score ≥ `0.85`); `moderate` when score ≥ `0.40`;
  otherwise `emerging`; `inferred` when nothing demonstrates the domain.
- **Confidence** (`domain_signals`): `high` requires ≥ 2 repositories, both
  language and keyword evidence, activity, and raw ≥ `2.4`; `medium` requires
  language **and** keyword evidence or ≥ 2 repositories; otherwise `low`.
- **Repository identity:** evidence is grouped by `full_name` (`owner/name`);
  `name` is display-only, so same-named repositories from different owners
  stay separate.
- **`score` is an *evidence score*, not a skill or proficiency
  measurement**, and strength levels make no seniority claims.
- Identical evidence always yields identical output.

Example `intelligence.domains[]` entry:

```json
{
  "name": "Backend",
  "strength": "strong",
  "score": 0.82,
  "repository_count": 2,
  "repositories": [
    {
      "full_name": "dev/auth-api",
      "name": "auth-api",
      "evidence": [
        {"type": "language", "value": "Python"},
        {"type": "topic", "value": "fastapi"}
      ]
    }
  ]
}
```

See [`docs/intelligence_v1.md`](docs/intelligence_v1.md) for the full
specification.

## API endpoints

| Method | Path                        | Description                                    |
|--------|-----------------------------|------------------------------------------------|
| GET    | `/health`                   | Liveness + DB readiness                        |
| GET    | `/`                         | SPA (or app info JSON if `frontend/dist` is absent) |
| GET    | `/auth/github`              | OAuth login: redirect to GitHub consent screen |
| GET    | `/auth/github/callback`     | OAuth callback: connect account + auto-sync   |
| POST   | `/auth/logout`              | Invalidate the session and clear its cookie    |
| POST   | `/api/v1/sync`              | Enqueue async GitHub ingestion (202)           |
| GET    | `/api/v1/sync/{job_id}`     | Query ingestion job status/counts              |
| GET    | `/api/v1/developers`        | List ingested developers                       |
| GET    | `/api/v1/developers/{username}` | Aggregated developer profile from PostgreSQL   |
| DELETE | `/api/v1/developers/{username}/fetched` | Remove a developer you fetched (signed in) |
| GET    | `/api/v1/me`                | Signed-in user's identity                      |
| GET    | `/api/v1/me/profile`        | Signed-in user's full profile                  |

The developer profile (`GET /api/v1/developers/{username}`) aggregates
persisted data into:

- `summary.total_repositories` / `total_events` / `languages`
- `summary.domains` — repositories per technical domain (baseline classifier)
- `summary.domain_signals` — legacy scored domain inference
  (`domain`, `score`, `confidence`, `evidence`, `repository_count`)
- `intelligence.domains` — TRACE Intelligence V1 domains with strength and
  per-repository evidence (see *Domain inference* above)
- `summary.events_by_domain` — activity volume per domain
- `summary.activity` — event counts per activity type (push, pull_request, …)
- `summary.events_per_month` — 12-month activity trend
- `repositories` — per-repo stats incl. `event_count` and `pushed_at`
- `recent_activity` — latest events with repo and timestamp

### GitHub OAuth (optional)

Register an OAuth app at https://github.com/settings/developers with a redirect
URI of `<your app URL>/auth/github/callback`, then set
`GITHUB_OAUTH_CLIENT_ID` and `GITHUB_OAUTH_CLIENT_SECRET`. Once a developer
visits `GET /auth/github` and approves access, their token is stored on their
developer record and every subsequent sync for them runs authenticated
(5000 req/hr instead of the anonymous 60 req/hr). Tokens are never returned by
the API; the "success/callback" exchange is exercised in the test suite with a
mocked GitHub HTTP client.

Interactive docs: `GET /docs` (Swagger UI).

## Current limitations / future work

**Limitations:**
- The background worker is **in-process** (an `asyncio` queue); PostgreSQL's
  `sync_jobs` table is the durable record. Jobs survive restarts: a job moves
  `queued -> running` only through an atomic claim (so it runs once even if
  delivered twice or seen by two instances), a sync longer than
  `SYNC_JOB_TIMEOUT_SECONDS` (900) is cancelled and marked failed, and every
  `SYNC_JOB_RECOVERY_INTERVAL_SECONDS` (60) a sweep re-enqueues queued jobs
  lost from memory and marks `running` jobs older than the timeout plus a
  60 s grace as failed (`interrupted`). Jobs interrupted by a graceful stop go
  back to `queued`. After a hard crash, an interrupted job is reported failed
  within about timeout + grace + interval, and is **not retried
  automatically** (start a new sync). A durable broker is not needed for M1.
- **Private repositories need the `repo` OAuth scope.** A sync the owner runs
  with their own token reads `GET /user/repos` (owned repositories, public
  and private) instead of `GET /users/{username}/repos` (public only), after
  checking the token belongs to that account. TRACE requests no OAuth scope,
  which GitHub limits to public data, so private repositories are not
  returned until the OAuth app asks for `repo`. That scope also grants write
  access (GitHub has no read-only private-repository scope for OAuth apps).
  Private *events* follow the same scope.
- **Each sync reads a bounded window**: at most
  `INGESTION_REPOS_PER_PAGE × INGESTION_REPOS_MAX_PAGES` repositories and
  `INGESTION_EVENTS_PER_PAGE × INGESTION_EVENTS_MAX_PAGES` events (GitHub's
  own feed is capped at 300 events from the last 30 days). A sync that reaches
  a limit is reported as truncated: `GET /sync/{id}` returns
  `repositories_limit`, `events_limit`, `repositories_truncated` and
  `events_truncated`, and profiles carry `sync_coverage` (`complete: false`).
  The worker records the exact pagination result in `sync_jobs` (revision
  `0003`) when a sync succeeds; it is never re-derived from counts or the
  current limits. Flags are `null` (unknown) for queued, running, failed and
  interrupted jobs and for syncs recorded before `0003`, and
  `sync_coverage.complete` is true only when the latest attempt succeeded and
  both flags are recorded as `false`. A developer whose data fills the last
  allowed page exactly is reported as truncated (GitHub gives no total to
  tell). `*_limit` fields show the limits configured now. The SPA does not
  display coverage yet.
- **Identity follows the GitHub account id.** A renamed account keeps its row.
  When a username is reused by a different account, the stale row is renamed
  to a `~former-<id>` placeholder (never a valid GitHub login), keeping its
  data, sessions and token, until that account signs in or is synced again.
- **Repositories are never pruned.** A repository deleted on GitHub stays in
  the snapshot unless its name is reused. A transferred repository moves to
  its new owner's profile when the new owner is synced in the same partition;
  events keep their original actor.
- No GitHub **webhooks** (pull-based sync only).
- Rate limits are handled gracefully but there is no OAuth token refresh.
- Domain inference is **deterministic and evidence-based**, not learned. It
  uses only repository metadata, language breakdowns, topics, and event
  activity — it does **not** use dependency/package manifests, README content,
  commit diffs, or third-party starred/contributed repositories, so sparse
  repos are under-signaled rather than overstated. Scores are evidence
  signals, **not verified expertise**.
- No metrics/tracing, no recommendation engine.

**Future work:**
- **Temporal skill evolution** — how a developer's domains and evidence
  change over time (recency-weighted scoring, domain trend lines) is future
  work; today's inference is a static snapshot of the persisted evidence.
- Learned/ML domain classifier behind the `DomainInference` protocol (ML-based
  inference is **not** implemented yet).
- Durable job broker, Alembic migrations, structured logging/metrics.
