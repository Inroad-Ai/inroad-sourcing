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

**PR #3** replaces the placeholder job with the first real research step:
**website discovery**. Given a company domain, the sourcing worker now
discovers, normalizes, classifies, prioritizes, and returns the most
useful first-party company URLs - homepage, careers/jobs, team/leadership,
product, engineering, news/blog, contact - using only low-cost first-party
sources (the homepage's own links, `robots.txt`, and sitemaps). A
completed run's `discovery` field holds the typed result:

```
research_company(run_id) -> CompanyResearchService -> WebsiteDiscoveryService
    -> resolve canonical root -> fetch homepage -> extract links
    -> fetch robots.txt (from the resolved root) -> discover sitemap(s)
    -> parse sitemap/sitemap-index -> normalize -> scope -> dedupe
    -> classify -> prioritize -> select -> WebsiteDiscoveryResult
```

**Website Discovery discovers useful company URLs. It does not recursively
crawl those URLs or extract company facts yet** - that's a future PR. See
"Website discovery" below for the full contract.

**A completed run now means website discovery finished (fully or
partially, see "Partial results" below). It still does not mean a company
dossier was generated** - no fact extraction, ATS job fetching, or LLM
processing happens yet.

## What this does NOT do yet

No recursive crawling (homepage links are output, not followed), no ATS
integrations (an external careers link like a Greenhouse board is
discovered and recorded, never called), no people/contact discovery, no
enrichment (Apollo/Hunter), no LLM calls, no browser automation
(Playwright), no Olostep fallback, and no matching/ranking. Nothing has
been migrated out of `inroad-api`; its company research flow is untouched.
See `CLAUDE.md` for the architectural boundary this service does and
doesn't own.

## Website discovery

### Sources

In order, each one optional except the homepage:

1. **Homepage** - fetched first; its final, post-redirect URL becomes the
   canonical `root_url` that every later step is derived from. Its `<a
   href>` links are extracted as candidates (output only - not followed).
2. **`robots.txt`** - fetched from the canonical root (`{root_url}/robots.txt`),
   parsed only for `Sitemap:` declarations.
3. **Sitemap(s)** - the sitemap(s) `robots.txt` declared, or
   `{root_url}/sitemap.xml` as a fallback if none were declared. Sitemap
   indexes are followed up to a strict depth limit.

Robots.txt and the sitemap fallback are always resolved against the
canonical root established by the homepage fetch - if the homepage
redirects to a different host, robots/sitemap requests go to the new host,
never the one the caller originally supplied.

### Security model (SSRF)

Every discovery fetch goes through `SafeFetcher`
(`app/net/fetcher.py`), the one module that calls `httpx`. Before any TCP
connection is opened, the target hostname is resolved and every resolved
IP is checked against loopback, private (RFC 1918), link-local, multicast,
unspecified/reserved ranges, and known cloud metadata addresses
(169.254.169.254, the AWS IMDSv2 IPv6 address) - see `app/net/ssrf.py`.
This happens in a custom `httpcore.AsyncNetworkBackend`
(`app/net/backend.py`), not a string check on the URL, so a hostname that
*resolves* to an unsafe address is rejected even though the URL itself
looks public. Redirects are never auto-followed by the HTTP client -
`SafeFetcher` owns a manual, bounded redirect loop so each hop is
independently revalidated before being followed; a public URL that
redirects to a private address is rejected.

**Known limitation, stated honestly:** hostname resolution and the TCP
connect happen back-to-back in the same call, which minimizes but does not
eliminate a DNS-rebinding race between this process's resolution and the
OS's connect. TLS certificate verification is never weakened - SNI and
hostname verification always use the original hostname, independent of
which validated IP the connection was pinned to.

### Limits and partial results

A single `DiscoveryBudget` (`app/domain/budget.py`), not scattered
counters, enforces every numeric limit in `DiscoveryPolicy`
(`app/domain/website_discovery.py`): total requests, sitemap count/depth,
URLs examined, response/decompressed byte caps, and an overall time
budget. Response and decompression limits are enforced while streaming,
not after buffering - a sitemap that would decompress far past the limit
is caught mid-decompression, never fully expanded in memory.

An optional source failing (robots.txt missing or malformed, one sitemap
in a set being broken, a limit being hit) produces a `DiscoveryWarning`
and the run continues with whatever was already found - it does not fail
the whole run. Only a homepage that can't be safely resolved or fetched is
fatal (`DiscoveryFatalError`, surfaced through the run's `error` field as
the generic `discovery_failed` code).

### Same-site / scope policy

Every candidate URL is classified into one of three scopes
(`app/discovery/scope_policy.py`, using `tldextract`'s registrable-domain
parsing - never a naive `hostname.endswith(domain)`):

- `root_site` - the exact resolved host or its `www.` equivalent. **Only
  this scope is ever fetched.**
- `same_organization_subdomain` - shares the registrable domain (e.g.
  `careers.company.com`). Recorded as a candidate, never fetched in this
  PR.
- `external` - a different registrable domain entirely (e.g. a Greenhouse
  board). Recorded with enough metadata for a future ATS-detection PR to
  use, never fetched.

### Classification and priority

Deterministic, no LLM: `app/discovery/classifier.py` assigns a `PageType`
from the URL path and anchor text; `app/discovery/prioritizer.py` holds
the one priority table every page type maps to. Final selection
(`app/discovery/selector.py`) caps per-category representation so a
sitemap with hundreds of blog posts can't crowd out the one careers page -
selection is deterministic, not random.

## Job ingestion (PR #6)

Real job openings from the **Greenhouse**, **Lever** and **Ashby** boards a
company's own site links to, kept as stable records across research runs.
Deterministic - no LLM, no browser. Off by default: set
`JOB_INGESTION_ENABLED=true`.

```
research_company(run_id) -> CompanyResearchService
    discovery -> crawl (reads ATS links off the pages it fetched)
              -> job ingestion  (alongside extraction)
                    -> adapter per board -> SafeFetcher -> provider API
                    -> normalized jobs -> sink -> Postgres, one transaction per board
              -> extraction (LLM)
```

- **Boards, not companies.** A job belongs to a *board*
  (`provider`, `region`, `board_token`); a job is unique per
  `(board, external_id)`, so repeated runs update the same rows. Which
  domains link to which boards lives in `domain_job_boards` and is never
  erased by a partial crawl. Board tokens keep their original case.
- **Lifecycle.** `first_seen_at`, `last_seen_at`, `last_checked_at`,
  `status` (`open`/`closed`). A job closes only after being absent from two
  `COMPLETE` scans at least an hour apart, both observed after its latest
  sighting. A failed, incomplete, stale or too-close scan never counts as an
  absence. Scans may commit out of order: ordering uses each scan's start time,
  not when it was written, and no commit order can produce an unsupported
  closure - though *when* a job closes can depend on the order scans arrived.
- **Completeness is proven, not assumed.** None of the three providers
  documents that a listing response is the whole board, so every capability
  flag in `app/ats/capabilities.py` ships `False`: jobs are ingested and
  refreshed, but **nothing closes** until the behavior is verified:

  ```bash
  uv run python scripts/validate_ats_provider.py greenhouse <board-token>
  uv run python scripts/validate_ats_provider.py lever <site> [--region eu]
  uv run python scripts/validate_ats_provider.py ashby <board-name>
  ```

  This hits real public APIs - run it by hand against boards you are happy
  to probe (use one with 100+ postings), never in CI.

  `scripts/validate_ats_provider_extended.py` does the fuller check (full Lever
  walk, `meta.total` equality, IDs, URLs, redirects, description encoding, enum
  coverage, size vs. caps, and a replay through the real adapters); it is
  throttled and capped, caches responses outside the repo, and reports
  `listing_state` so a failed fetch can never look like an empty board.
  `scripts/analyze_ats_validation_cache.py` re-analyzes that cache offline. The
  first full run, its evidence and its open decisions are in
  `docs/ats-validation/REPORT.md`.
- **Limits** (`JobBoardPolicy`): 3 boards/run, 20 pages/board, 45 requests,
  2,000 jobs/board, 8 MiB compressed / 12 MiB decompressed responses (sized for
  the ~9x worst-case JSON memory inflation across 2 concurrent boards; a larger
  listing fails closed), 5M characters of HTML parsed per scan (descriptions
  beyond it are skipped - the jobs are kept, and a skipped description never
  overwrites one already stored), 60 s overall. Each board's database
  transaction waits at most 10 s for a lock and 30 s per statement.
- **Reporting.** `GET /v1/company-research/{id}` gains an optional `jobs`
  summary (per-board outcome, reason, a `persistence_error` code such as
  `lock_timeout` when the write failed, and counts - not the jobs themselves),
  also present on failed runs, since job ingestion commits independently of
  extraction. There is no jobs read endpoint yet.
- **Which pages count.** A board link is only trusted from the home page and
  careers/jobs pages; blog, customer, news and other pages are ignored, since
  they link to partners and customers rather than the company's own board.
- **Not followed:** custom-domain boards (`careers.acme.com/?gh_jid=...`),
  iframe/script embeds, and other ATS providers.

## Company signals (PR #7, disabled)

Evidence-backed company events - funding, acquisition, leadership change,
explicit hiring announcement, expansion, partnership, product launch,
layoff - read from a company's **own** news/press/blog pages and feeds, plus
GDELT as an experimental third-party index. Deterministic rules, no LLM, no
scoring. **Every flag is off**, so nothing is collected:
`docs/signals/DESIGN.md` is the contract and section 15 lists what must be
true before collection is enabled anywhere.

```
POST /v1/company-signals -> signal_runs row -> arq collect_company_signals
    -> CompanySignalService: first-party, then GDELT (each: fenced lease,
       collect, persist in its own transaction)
    -> run verdict + per-provider summary
GET  /v1/company-signals/runs/{id}     the run and its summary
GET  /v1/company-signals?domain=...    signals, newest first, with coverage
```

- **Nothing is "verified".** Each signal says who claims it
  (`company_statement` / `third_party_report`), what its evidence was checked
  against (`excerpt_in_fetched_page` / `excerpt_in_fetched_feed` /
  `provider_metadata_only`), and `independent_verification: "unverified"`.
- **Dates stay apart**: the event date (only with the source's own dating
  phrase), the publication date (with where it came from), GDELT's
  seen-date, and when we observed it. `currency` is computed at read time
  and is `false` whenever anything is unknown; `blockers` says why.
- **Absence is not evidence.** `coverage` reports each provider's last
  attempt, so "no signals" is distinguishable from "could not look".
- **Runs**: at most 40 requests each, a 180 s ceiling, at most 3 attempts,
  and a 5-minute recovery sweep (`recover_signal_runs`) so no run stays
  pending or running. The run summary says, per provider, whether its data
  was `collected` now or `reused` from a recent collection.

### Flags

| Variable | Default | When `false` |
|---|---|---|
| `SIGNAL_COLLECTION_ENABLED` | `false` | `POST` is `503`; a queued job fails its run as `collection_disabled` without fetching |
| `SIGNAL_PROVIDER_FIRST_PARTY_ENABLED` | `false` | first-party is `disabled` in the summary |
| `SIGNAL_PROVIDER_GDELT_ENABLED` | `false` | GDELT is `disabled`; no rate gate is built |

Flags are read when the worker and API start: change them with a restart.

### Examples (with the flags on, e.g. a staging validation)

```bash
curl -X POST localhost:8000/v1/company-signals \
  -H 'content-type: application/json' \
  -d '{"domain": "acme.com", "request_id": "c-123"}'
# -> 202 {"id": "...", "status": "pending", "attempt": 0, ...}
# (flags off -> 503 {"error": {"code": "signal_collection_disabled", ...}})

curl localhost:8000/v1/company-signals/runs/<id>
# -> {"status": "completed", "collection_status": "partial",
#     "summary": {"requests_made": 23, "providers_collected": 1,
#       "providers_reused": 0, "providers": [{"provider": "first_party",
#       "outcome": "partial", "failure_code": "item_limit_reached",
#       "data": "collected", ...}, {"provider": "gdelt",
#       "outcome": "disabled", "data": "none", ...}]}}

curl 'localhost:8000/v1/company-signals?domain=acme.com&limit=20&current_only=true'
# -> {"coverage": [...], "signals": [...], "next_cursor": "..." | null}
```

### Operating it

- The worker runs both jobs (`arq app.jobs.worker.WorkerSettings`); no new
  process. GDELT pacing needs the worker's Redis (it fails closed without
  it); first-party does not.
- Logs carry run ids, providers, outcomes, codes, counts and durations -
  never URLs, titles, excerpts or exception text (an exception is logged as
  its class and code location).
- Provider validation is manual and never runs in CI:
  `scripts/validate_signal_provider.py` (first-party, live, throttled, writes
  aggregates to the repo and page text only outside it) and
  `scripts/validate_gdelt_offline.py` (no request to GDELT). Results:
  `docs/signals/validation/REPORT.md`.

## Security

`/v1/company-research` has no authentication. This service is intended to
sit on the private network, called by other Inroad services, not exposed
publicly. `inroad-docs`'s `six-month-plan.md` §13.4 plans service-to-service
JWTs issued by a token broker (`inroad-api`'s A-03 work item), but that
broker doesn't exist yet anywhere in the platform. Authentication here is
explicitly deferred, not silently assumed safe - don't expose this service's
port outside a trusted network until A-03 lands and this endpoint is wired
to verify its tokens.

`/v1/company-signals` is the same, with a sharper edge once collection is
on: each accepted `POST` makes up to 40 outbound requests to the domain it
names, and a new `request_id` always makes a new run. Enabling signal
collection therefore requires caller authentication (A-03) or an ingress
allow-list plus a per-caller rate limit in front of it (DESIGN.md section
15) - network placement alone is not enough.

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
| `JOB_INGESTION_ENABLED` | Ingest jobs from ATS boards linked on the company's site | `false` |
| `SIGNAL_COLLECTION_ENABLED` | Company-signal collection at all (PR #7) | `false` |
| `SIGNAL_PROVIDER_FIRST_PARTY_ENABLED` | The first-party signal provider | `false` |
| `SIGNAL_PROVIDER_GDELT_ENABLED` | The experimental GDELT provider | `false` |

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
# -> 200 {"status": "completed", "discovery": {"schema_version": 1,
#   "root_url": "https://stripe.com", "pages": [...], "stats": {...},
#   "warnings": [...]}, ...} once the worker has processed it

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

## Running website discovery manually

Outside the full job lifecycle, for quick manual checks against real
sites:

```bash
uv run python -c "
import asyncio
from app.services.website_discovery import WebsiteDiscoveryService

async def main():
    result = await WebsiteDiscoveryService().discover('stripe.com')
    print(result.root_url, result.stats)
    for p in result.pages:
        print(' ', p.page_type.value, p.priority, p.url)

asyncio.run(main())
"
```

This calls the real network (subject to the SSRF/size/timeout limits above)
- don't run it against a target you don't have permission to probe, and
don't do this in CI.

## Health and readiness

- `GET /health` - process liveness. Always `200` once the process is up;
  never fails because a dependency is temporarily down.
- `GET /ready` - dependency readiness. `200` only when Postgres and Redis
  both answer; `503` with a per-dependency breakdown otherwise.
