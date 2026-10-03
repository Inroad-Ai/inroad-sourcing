# CLAUDE.md

This file defines how you work in this repository. Read it before making any
change.

## What this project is

Inroad's sourcing service: everything that fetches the outside world. One of
four services under the `Inroad-Ai` GitHub org (`inroad-api`, `inroad-sourcing`,
`inroad-intelligence`, plus `inroad-docs` for architecture and planning docs).
Reference `inroad-docs`'s `docs/six-month-plan.md` §13 for the full service
split rationale before making a structural decision here.

## What this service owns

Acquisition and normalization of external, public data: website and ATS
discovery, crawling, scraping, sitemap/robots.txt handling, job fetching and
normalization, public company information, hiring signals, and people/contact
sourcing and enrichment (Apollo/Hunter). It owns the `sourcing` Postgres
schema in the shared Inroad cluster - never another service's schema, and
never reads another service's tables directly for convenience; go through
that service's API or a read-only view it publishes.

## What this service does NOT own

Authentication, user profile/product state, application tracking, outreach
delivery, billing, candidate/company ranking, recommendation scoring, or
learning/evaluation. Those belong to `inroad-api` or `inroad-intelligence`.
If a task here starts needing one of these, stop and flag it rather than
building it in this repo.

## Architecture rules

Same layer split as `inroad-api`:

- `api/` — HTTP only. Parse request, call a service, return response. No
  business logic, no direct DB calls.
- `services/` — business logic. Should not know it's running behind FastAPI.
- `jobs/` — arq job definitions. Long-running work (a crawl, an enrichment
  batch) runs here, never inline inside an HTTP request.
- `schemas/` — every request/response gets a Pydantic model here.
- `models/` — SQLAlchemy ORM models, all under the `sourcing` schema
  (`app/models/base.py`'s `Base`).
- `db/` — the only layer allowed to touch Postgres directly. Services call
  `db/`, never the reverse; routers never touch `db/` directly. Unlike
  `inroad-api`, this service's tables have no `user_id` - sourcing owns
  execution/acquisition state, not product state, so there's no per-user
  authorization filter to enforce here. The one boundary rule that does
  apply: never a cross-service DB foreign key. A `sourcing` table does not
  reference another service's schema, and nothing here reads another
  service's tables for convenience.
- `core/` — config, logging, database, redis, errors. Nothing outside
  `core/` reads `os.environ` directly.
- `utils/` — small, pure, dependency-free helpers (domain normalization).
  Nothing here touches Postgres, Redis, or HTTP.

A `pipelines/` layer (LangGraph or similar) gets added only once a feature
actually needs graph orchestration, not ahead of it.

## Company research job lifecycle (PR #2)

The first real sourcing-domain contract, proving request -> sourcing API ->
Postgres run -> Redis/arq -> sourcing worker -> run state transition ->
status API. See README for the API contract and example requests.

- **Status lifecycle:** `pending -> running -> completed` or
  `pending -> running -> failed`. No other transitions are valid.
- **Claiming:** `app/db/research_run.py`'s `claim_run` is an atomic
  `UPDATE ... WHERE status = 'pending'`. This is what makes the worker safe
  against arq retries and at-least-once redelivery - a second invocation of
  the same job sees `rowcount == 0`, no-ops, and leaves the run exactly as
  the first invocation left it. Never add a second way to start a run; this
  is the only safe entry point.
- **Idempotency:** backed by a database `UNIQUE` constraint on
  `request_id`, not a `SELECT` then `INSERT` - two concurrent requests with
  the same `request_id` race at the database, and `ON CONFLICT DO NOTHING`
  means exactly one of them gets the row. The same `request_id` reused with
  a different `domain` is a `409`, not a silently-accepted duplicate -
  don't change this to "last write wins" without a very good reason.
- **Dispatch failure:** if the Postgres row is created but the Redis
  enqueue fails, the service marks the run `failed` immediately
  (`error_code: "dispatch_failed"`) rather than leaving it `pending`
  forever with no explanation. This is the chosen tradeoff for this PR, not
  an outbox/event system - revisit only with a demonstrated need (repeated
  dispatch failures losing real work, not just this one failure mode).
- **Failure fields:** `error_code`/`error_message` on a failed run are
  public-facing through the status API. Never put a raw exception string,
  stack trace, or anything internal there - log full detail with
  `logger.exception`, persist a short, generic, pre-defined message.
- **No research yet:** `app/jobs/research_company.py`'s placeholder does
  nothing but prove the lifecycle executes. A completed run means the
  placeholder ran successfully, not that any company data was fetched.
  Don't let a future PR quietly redefine "completed" without updating this
  file and the README.

## Security boundary

No authentication on `/v1/company-research` yet. This service is intended
to run on the private network, called by other Inroad services - not
exposed publicly. `inroad-docs`'s `six-month-plan.md` §13.4 describes
service-to-service JWTs issued by a token broker (`inroad-api`'s A-03 work
item); that broker does not exist yet anywhere in the platform. Treat
authentication here as explicitly deferred, not implicitly safe. Don't add
a bespoke auth scheme to this service - wait for A-03 and wire this
endpoint to verify its tokens then.

## Database rules

- PostgreSQL only, accessed through SQLAlchemy 2.0 async plus asyncpg.
- Every schema change is a migration file in `alembic/versions/`, committed
  to git. Never a manual change against the database, and
  `Base.metadata.create_all` is never called anywhere.
- All of this service's tables live under the `sourcing` schema. Alembic's
  `env.py` creates that schema automatically if missing, commits that
  creation on its own (see the comment in `env.py` - it does not touch any
  other schema, and its `include_name` filter stops autogenerate from ever
  diffing or offering to drop another service's tables on the shared
  database).
- Don't create tables ahead of the feature that needs them.

## Background jobs

- arq + Redis, same as the rest of Inroad. No Celery, no RabbitMQ, no Kafka.
- A job that needs its own DB session opens one from
  `app.core.database.async_session_factory`, not through a FastAPI
  dependency.
- The worker is a separate process from the API
  (`arq app.jobs.worker.WorkerSettings`), started independently, never
  spawned by `app/main.py`'s lifespan. The worker needs its own
  `configure_logging()` call (see `app/jobs/worker.py`'s `on_startup`
  hook) - it does not import `app/main.py`, so nothing configures logging
  for it otherwise.
- A job takes the row id the service already created (e.g.
  `research_company(run_id)`), never the raw request payload - that's what
  makes an arq retry or redelivery resumable/no-op-able against the same
  row instead of creating duplicate work. See the company research job
  lifecycle section below.

## Secrets

Real secrets live in `.env` only, never committed. `.env.example` holds the
template with placeholder values.

## Naming conventions

- Python: snake_case, files and variables.
- Database: snake_case, plural table names, under the `sourcing` schema.
- Env vars: no prefix requirement yet (small config surface); match
  `inroad-api`'s `INROAD_` convention if this service's env surface grows
  enough to need namespacing.

## What not to build without being asked

Crawling, scraping, sitemap/robots.txt handling, ATS integrations, people
discovery, contact enrichment, LLM calls, company intelligence, or
matching/ranking are all explicitly out of scope until a task asks for them
by name. This repo's early PRs are foundation work: config, database, redis,
health checks, logging, Docker, CI, then the execution-plumbing contract
(company research job lifecycle). Don't get ahead of the task - a PR that
proves the lifecycle is not the PR that implements the crawler.

## Ambiguity

If a requirement is genuinely unclear, or a decision would lock in something
structural (a new top-level folder, a new dependency, a new external
service, a schema change), ask before proceeding rather than guessing.

## Testing

Run the existing test suite before committing. No test depends on a real
external network call. `DATABASE_URL` and `REDIS_URL` need to be set (see
`.env`) because the engine and pool are constructed at import time;
dependency-reachability checks themselves are monkeypatched per test.

## What's tracked vs local only

Tracked in git:
- All source code in `app/`
- `alembic/versions/` (every migration file, always, even when empty)
- `.env.example` (template, placeholder values only)
- `Dockerfile`, `pyproject.toml`, `uv.lock`, config files
- `CLAUDE.md`, `README.md`

Never tracked, local only:
- `.env`, `.venv/`, `__pycache__/`, `.pytest_cache/`, `.ruff_cache/`,
  `.mypy_cache/`

## Voice

Direct, plain, not corporate. Write like an engineer explaining something to
another engineer.
