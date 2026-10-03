# inroad-sourcing

Everything that fetches the outside world. One of four services under the
`Inroad-Ai` GitHub org:

- `inroad-api` — FastAPI product backend, user-facing
- `inroad-sourcing` (this repo) — crawling, scraping, source discovery,
  company/job/contact data acquisition
- `inroad-intelligence` — scoring, ranking, matching
- `inroad-docs` — architecture and planning documentation

See `inroad-docs`'s `docs/six-month-plan.md` for the full rationale behind
the four-service split and `CLAUDE.md` in this repo for the engineering
boundaries that keep it that way.

## What this currently does

**PR #1** laid the infrastructure: FastAPI app, typed settings, async
Postgres (SQLAlchemy 2.0 + asyncpg) scoped to this service's own `sourcing`
schema in the shared Inroad cluster, a Redis/arq pool, structured JSON
logging, `/health` + `/ready`, Docker, Ruff, mypy, pytest, and CI.

**PR #2** adds the first real sourcing-domain contract: the company-research
job lifecycle. This proves the full path -

```
POST /v1/company-research -> sourcing API -> Postgres run -> Redis/arq
    -> sourcing worker -> run state transition -> GET status
```

- `POST /v1/company-research` - validates and normalizes a `domain`,
  enforces idempotency on a caller-supplied `request_id`, creates a
  `sourcing.research_runs` row, enqueues the `research_company` arq job,
  and returns `202 Accepted` immediately.
- `GET /v1/company-research/{run_id}` - returns the run's current state
  (`pending` / `running` / `completed` / `failed`), `404` if unknown.
- A worker process (`app/jobs/worker.py`, `app/jobs/research_company.py`)
  that atomically claims a pending run, does placeholder work, and marks it
  completed or failed. Safe against arq retries/redelivery: claiming is an
  atomic `pending -> running` DB update, so a duplicate invocation of the
  same job is a no-op against a run that's already running or finished.
- Idempotency backed by a database `UNIQUE` constraint on `request_id`
  (`INSERT ... ON CONFLICT DO NOTHING`, not a check-then-insert), so two
  concurrent requests with the same `request_id` race safely at the
  database and resolve to the same run.

**A completed run currently means the placeholder job executed
successfully. It does not mean company information was fetched** - no
crawling, scraping, ATS discovery, or research of any kind happens yet.

## What this does NOT do yet

No crawling, scraping, sitemap or robots.txt handling, ATS integrations,
real company research, people/contact discovery, enrichment (Apollo/Hunter),
LLM calls, or matching/ranking. Nothing has been migrated out of
`inroad-api`; its company research flow is untouched. See `CLAUDE.md` for
the architectural boundary this service does and doesn't own.

## Security

`/v1/company-research` has no authentication. This service is intended to
sit on the private network, called by other Inroad services, not exposed
publicly. `inroad-docs`'s `six-month-plan.md` §13.4 plans service-to-service
JWTs issued by a token broker (`inroad-api`'s A-03 work item), but that
broker doesn't exist yet anywhere in the platform. Authentication here is
explicitly deferred, not silently assumed safe - don't expose this service's
port outside a trusted network until A-03 lands and this endpoint is wired
to verify its tokens.

## Local setup

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env
docker compose up -d        # Postgres + Redis
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --port 8001   # API process
uv run arq app.jobs.worker.WorkerSettings          # worker process, separate terminal
```

The API and the worker are two separate processes, same as `inroad-api`'s
uvicorn + arq split. The API never starts the worker and the worker never
serves HTTP - a job enqueued with no worker running just sits in Redis
until one is started.

### Environment variables

See `.env.example` for the full list with explanations. At minimum:

| Variable | Purpose | Default |
|---|---|---|
| `ENV` | `development` \| `staging` \| `production` | `development` |
| `LOG_LEVEL` | `DEBUG` \| `INFO` \| `WARNING` \| `ERROR` | `INFO` |
| `DATABASE_URL` | Postgres connection string (asyncpg driver) | empty; required outside `development` |
| `REDIS_URL` | Redis connection string for arq | `redis://localhost:6379` |

## Tests

```bash
uv run pytest
```

Tests do not require a reachable Postgres or Redis at the network level for
most cases - dependency checks in `/ready` are monkeypatched. `DATABASE_URL`
still needs to be set (see `.env`) because the SQLAlchemy engine is built at
import time, same as `inroad-api`.

## Lint, format, type check

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy app
```

## Docker

One image, two commands - the API and the worker never need separate
images:

```bash
docker build -t inroad-sourcing .

# API
docker run -p 8001:8001 --env-file .env inroad-sourcing

# worker (override the entrypoint's default command)
docker run --env-file .env --entrypoint arq inroad-sourcing app.jobs.worker.WorkerSettings
```

The image runs as a non-root user, exposes `8001`, and has a `HEALTHCHECK`
against `/health` (the API container only - the worker container serves no
HTTP, so it has no healthcheck of its own yet). `$PORT` is honored at
startup for platforms that inject it (Render, Fly, etc).

## Example: company research lifecycle

```bash
curl -X POST http://localhost:8001/v1/company-research \
  -H "Content-Type: application/json" \
  -d '{"domain": "https://www.stripe.com/pricing", "request_id": "some-caller-id"}'
# -> 202 {"id": "...", "domain": "stripe.com", "status": "pending", ...}

curl http://localhost:8001/v1/company-research/<id>
# -> 200 {"status": "completed", ...} once the worker has processed it

# Same request_id again returns the same run, does not enqueue a second job:
curl -X POST http://localhost:8001/v1/company-research \
  -H "Content-Type: application/json" \
  -d '{"domain": "stripe.com", "request_id": "some-caller-id"}'
# -> 202, same "id" as before

# Same request_id, different domain: a conflict, not silently accepted.
curl -X POST http://localhost:8001/v1/company-research \
  -H "Content-Type: application/json" \
  -d '{"domain": "other.com", "request_id": "some-caller-id"}'
# -> 409 {"error": {"code": "request_id_conflict", ...}}
```

## Health and readiness

- `GET /health` - process liveness. Always `200` once the process is up;
  never fails because a dependency is temporarily down.
- `GET /ready` - dependency readiness. `200` only when Postgres and Redis
  both answer; `503` with a per-dependency breakdown otherwise.
