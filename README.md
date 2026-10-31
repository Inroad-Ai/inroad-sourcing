# inroad-sourcing

Everything that fetches the outside world. One of the repos under the
`Inroad-Ai` GitHub org:

- `inroad-api` — FastAPI product backend: users, auth, profile, matching
  Stage B (ranking), saved companies, Apollo/Hunter enrichment (per user),
  outreach, and the only API the browser talks to. The only caller of this
  service.
- `inroad-web` — Next.js frontend; talks only to `inroad-api`
- `inroad-sourcing` (this repo) — public company data: company discovery,
  crawling, Olostep gap-filling, LLM extraction with evidence, ATS job
  boards, public people named on company pages, news and signals, freshness.
  Holds no user data.
- `inroad-intelligence` — matching (the opportunity feed); reads this
  service's signal feed
- `inroad-docs` — architecture and planning documentation

The current-state architecture (diagrams, data flow, ownership, flags) is
`inroad-docs`'s `docs/architecture/system-architecture.md`; the migration
detail and open gaps are in `docs/architecture/sourcing-migration.md`. See
`docs/six-month-plan.md` there for the rationale behind the split and
`CLAUDE.md` in this repo for the engineering boundaries that keep it that
way.

## What this currently does

Today a research run is: website discovery -> controlled crawl (PR #4) ->
budgeted Olostep gap-filling (when enabled) -> LLM extraction with verified
evidence (PR #5, Anthropic, Gemini, Groq or ModelScope) alongside ATS job ingestion (PR #6,
when enabled) -> one fenced completion; the result is read as dossier v2.
Company discovery, people runs (PR #8) and signal runs (PR #7) are separate
run types. See "API contract" below for the routes. The PR-by-PR history
follows; statements like "does not do yet" in the older PR notes were true
when written and are superseded by the sections after them.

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

## What this does NOT do

No Apollo/Hunter or other vendor enrichment (that stays in `inroad-api`, per
user, with the user's own keys), no people discovery beyond the company's
own site, no browser automation (Playwright), no ATS providers beyond
Greenhouse/Lever/Ashby/SmartRecruiters/Workable/Recruitee and no custom-domain or embedded boards, no
matching/ranking (`inroad-api`'s Stage B) and no user data of any kind.
`inroad-api` calls this service for research and match discovery by default
(`INROAD_RESEARCH_BACKEND=sourcing`, `INROAD_MATCH_DISCOVERY_BACKEND=sourcing`);
its legacy in-API path still exists behind those flags. See `CLAUDE.md` for
the architectural boundary this service does and doesn't own.

## API contract

Every `/v1/*` route needs an A-03 service token with the scope shown (see
"Security"); a run belongs to the calling service and another caller's run
is a `404`. `POST`s are idempotent per (caller, `request_id`) and return
`202` at once; the work runs in the worker.

| Route | Scope | Notes |
|---|---|---|
| `POST /v1/company-research` | `research:collect` | `{domain, request_id, max_age_seconds?}`. With `max_age_seconds` (0 to 30 days) the caller's in-flight run for the domain, or one completed within that age, is returned instead (`reused: true`); `0` reuses only an in-flight run (forced refresh). |
| `GET /v1/company-research/{id}` | `research:read` | Run state plus `discovery`, `crawl`, `extraction` and `jobs` summaries |
| `GET /v1/company-research/{id}/results` | `research:read` | Facts with evidence and source pages; `409` until completed |
| `GET /v1/company-research/{id}/dossier` | `research:read` | Dossier v2 (`schema_version` 2): overview, products, leadership, engineering, hiring and openings, documents, per-category coverage and `fresh_until`, partial failures, usage; `409` until completed. Contract fixture in `tests/contract/`, shared with `inroad-api` |
| `POST /v1/company-research/{id}/retry` | `research:collect` | Re-offers a run that failed for a retryable reason; counts against the run-creation quota |
| `POST /v1/company-discovery` | `research:collect` | `{request_id, roles (1-4), keywords (<=6), locations (<=2), remote, max_candidates (<=15), exclude_domains}`; criteria must be short generic terms (emails, URLs, profile links, phone numbers refused). `503 discovery_disabled` unless `COMPANY_DISCOVERY_ENABLED` |
| `GET /v1/company-discovery/{id}` | `research:read` | Candidates with evidence, resolution and confidence |
| `POST /v1/company-people/runs` | `people:collect` | `{domain, request_id}`; `503` unless people collection and the first-party provider are enabled |
| `GET /v1/company-people/runs/{id}` | `people:collect` | Run state, no personal data |
| `GET /v1/company-people?domain=` | `people:read` | People the company's own site lists, with roles, published channels, provenance; `503` unless `PEOPLE_READ_ENABLED` |
| `POST /v1/company-signals` | `signals:collect` | `{domain, request_id}`; `503` while signal collection or every provider is disabled |
| `GET /v1/company-signals/runs/{id}` | `signals:collect` | Run and per-provider summary |
| `GET /v1/company-signals?domain=` | `signals:read` | Signals, newest first, with coverage |
| `GET /v1/company-signals/feed?cursor=\|since=&limit=` | `signals:read` | Active signals across every company, oldest first by `(created_at, id)`, for `inroad-intelligence`; resume from `next_cursor` |

`GET /health` and `GET /ready` need no token.

### Feature flags and defaults

Every collector is off by default; flags can refuse a request but never
admit one without a verified token. They are read at startup.

| Variable | Default | Effect |
|---|---|---|
| `LLM_PROVIDER` | `anthropic` | Extraction provider (`anthropic`, `gemini`, `groq`, or `modelscope`; `GEMINI_MODEL`/`GROQ_MODEL`/`MODELSCOPE_MODEL` have no default) |
| `OLOSTEP_COLLECTION_ENABLED` | `false` | Olostep gap-filling during research (at most `OLOSTEP_MAX_CALLS_PER_RUN`, 4) |
| `COMPANY_DISCOVERY_ENABLED` | `false` | `/v1/company-discovery`; the job re-checks it (8 Olostep calls per run, 20 runs/h per caller) |
| `JOB_INGESTION_ENABLED` | `false` | ATS openings from Greenhouse/Lever/Ashby/SmartRecruiters/Workable/Recruitee |
| `PEOPLE_COLLECTION_ENABLED`, `PEOPLE_PROVIDER_FIRST_PARTY_ENABLED`, `PEOPLE_READ_ENABLED` | `false` | People runs and reads; any of them on requires an explicit `ENV` and a valid `PEOPLE_SUPPRESSION_KEYS`, or the process refuses to start |
| `SIGNAL_COLLECTION_ENABLED`, `SIGNAL_PROVIDER_FIRST_PARTY_ENABLED`, `SIGNAL_PROVIDER_GDELT_ENABLED`, `SIGNAL_DISCOVERY_FALLBACK_ENABLED` | `false` | Signal runs (see "Company signals") |
| `SERVICE_AUTH_TRUSTED_ISSUERS` | empty | A-03 public keys; empty = every `/v1/*` route `503` |
| `RESEARCH_*_CALLERS`, `PEOPLE_*_CALLERS`, `SIGNAL_*_CALLERS` | empty | Per-scope caller allow-lists; empty refuses everyone |

### Worker and recovery crons

One worker process (`arq app.jobs.worker.WorkerSettings`, queue
`ARQ_QUEUE_NAME`, default `arq:sourcing`, never arq's shared default) runs
`research_company`, `discover_companies`, `collect_company_people` and
`collect_company_signals`, plus four recovery crons:
`recover_research_runs` and `recover_signal_runs` and `recover_people_runs`
every 5 minutes, `recover_discovery_runs` every 5 minutes offset by one.
They re-offer runs whose lease expired (at most 3 claims), fail exhausted or
lost runs (`abandoned`, `dispatch_lost`), and never create work. Research
recovery acts on every run in its database, so never point a worker at a
database whose runs are not meant to be retried.
`scripts/run_dev_worker.py` is the local full-stack worker
(`inroad-docs/local/inroad-local.sh`); `scripts/run_one_research_job.py`
runs exactly one research job from an isolated queue for a controlled live
run.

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

### Language consistency

Research output is kept in English so a single company's facts do not mix
languages. This is deterministic, no LLM language detection:

- `SafeFetcher` sends `Accept-Language: en-US,en;q=0.9`, so servers that
  negotiate language return English when they can.
- `app/discovery/locale_filter.py` drops locale-prefixed duplicates
  (`/de/about`, `/fr/about`) on sites whose homepage declares English, so
  those translations do not compete for crawl slots. A language-code
  segment counts as a translation only once the site shows it uses locale
  prefixes (an `/en/` page, or a prefixed page mirroring an unprefixed one
  like `/de/about` next to `/about`), so English sections like
  `/hr/benefits` are kept. A site that declares a non-English homepage
  language is left untouched, so fully non-English companies still produce
  results.
- On an English site (by the homepage's language; no homepage counts as
  English), extraction keeps only English documents
  (`app/extraction/planner.py`), falling back to all of them if there are
  none. A non-English site keeps every document.
- Extraction prompts require fact text in English while keeping each
  evidence quote verbatim in its original language (the quote check needs
  verbatim text).

## Job ingestion (PR #6)

Real job openings from the **Greenhouse**, **Lever**, **Ashby**,
**SmartRecruiters**, **Workable** and **Recruitee** boards a company's own
site links to (SmartRecruiters without descriptions: its listing has none), kept as stable records across research runs.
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
GET  /v1/company-signals/feed          every company's active signals, oldest first (intelligence)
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

Each request needs a service token with `signals:collect` (runs) or
`signals:read` (the list); headers omitted below.

```bash
curl -X POST localhost:8001/v1/company-signals \
  -H 'content-type: application/json' \
  -d '{"domain": "acme.com", "request_id": "c-123"}'
# -> 202 {"id": "...", "status": "pending", "attempt": 0, ...}
# (flags off -> 503 {"error": {"code": "signal_collection_disabled", ...}})

curl localhost:8001/v1/company-signals/runs/<id>
# -> {"status": "completed", "collection_status": "partial",
#     "summary": {"requests_made": 23, "providers_collected": 1,
#       "providers_reused": 0, "providers": [{"provider": "first_party",
#       "outcome": "partial", "failure_code": "item_limit_reached",
#       "data": "collected", ...}, {"provider": "gdelt",
#       "outcome": "disabled", "data": "none", ...}]}}

curl 'localhost:8001/v1/company-signals?domain=acme.com&limit=20&current_only=true'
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

`/v1/company-research`, `/v1/company-discovery`, `/v1/company-people` and
`/v1/company-signals` require an A-03 service token
(`Authorization: Bearer <jwt>`): Ed25519-signed by `inroad-api`, audience
`inroad-sourcing`, at most 15 minutes long, carrying the route's scope
(`research:collect` to create a research or discovery run, `research:read`
to read one; `people:collect` / `people:read`; `signals:collect` /
`signals:read`). Verification keys are public keys in
`SERVICE_AUTH_TRUSTED_ISSUERS`; with none configured every such route
answers `503 service_auth_unavailable`. Callers must also be on the
route's allow-list (`RESEARCH_COLLECT_CALLERS`, `RESEARCH_READ_CALLERS`,
`PEOPLE_*_CALLERS`, `SIGNAL_*_CALLERS`; empty refuses everyone) and inside their per-caller
quota (`429 quota_exceeded`; quota backend down is `503`). Refusals happen
before the request body is read or the database is touched. Generate a
local keypair with `uv run python scripts/generate_service_keypair.py` in
`inroad-api`. Still keep this service on the private network.

`/v1/company-signals` has a sharper edge once collection is on: each
accepted `POST` makes up to 40 outbound requests to the domain it names, and
a new `request_id` always makes a new run. A-03 authentication and the
per-caller quota are in place; DESIGN.md section 15's other gates still have
to be met before collection is enabled anywhere - network placement alone is
not enough.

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
| `ARQ_QUEUE_NAME` | This service's own arq queue | `arq:sourcing` |
| `ANTHROPIC_API_KEY` / `GEMINI_API_KEY` / `GROQ_API_KEY` / `MODELSCOPE_API_KEY`, `OLOSTEP_API_KEY` | Provider keys (sourcing's own, never copied from `inroad-api`) | empty |
| `SERVICE_AUTH_TRUSTED_ISSUERS` | A-03 verification keys | empty (every `/v1/*` route `503`) |

Collector flags and allow-lists: see "Feature flags and defaults" above.

## Tests

```bash
uv run pytest
```

`DATABASE_URL` and `REDIS_URL` need to be set (see `.env`) because the
SQLAlchemy engine and Redis pool are built at import time, same as
`inroad-api`; `/ready`'s dependency checks are monkeypatched. Database tests
create and migrate a dedicated test database named by
`SOURCING_TEST_DB_NAME` (default `inroad_sourcing_test`), each test inside a
rolled-back transaction. When another stack shares the machine, give the run
its own database and Redis DB:

```bash
SOURCING_TEST_DB_NAME=inroad_sourcing_p4_test \
  REDIS_URL=redis://localhost:6379/14 uv run pytest
```

(`inroad-docs/docs/architecture/sourcing-migration.md` section 12 lists the
migration tests that are skipped in that shared-machine run.)

`tests/conftest.py` blanks every provider key (Anthropic, Gemini, Groq,
ModelScope, Olostep), turns Olostep collection and company discovery off and
pins `LLM_PROVIDER=anthropic` whatever `.env` says, and refuses any DNS lookup of
a non-loopback name and any non-loopback connection - so a missing mock
fails instead of reaching, and billing, a provider.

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

Every request needs a service token (see Security); `$COLLECT` and `$READ`
below are tokens with `research:collect` and `research:read`. Without one
the answer is `401 missing_service_token`, or `503
service_auth_unavailable` when no keys are configured.

```bash
curl -X POST http://localhost:8001/v1/company-research \
  -H "Authorization: Bearer $COLLECT" \
  -H "Content-Type: application/json" \
  -d '{"domain": "https://www.stripe.com/pricing", "request_id": "some-caller-id"}'
# -> 202 {"id": "...", "domain": "stripe.com", "status": "pending", ...}

curl -H "Authorization: Bearer $READ" http://localhost:8001/v1/company-research/<id>
# -> 200 {"status": "completed", "discovery": {"schema_version": 1,
#   "root_url": "https://stripe.com", "pages": [...], "stats": {...},
#   "warnings": [...]}, ...} once the worker has processed it

# Same request_id again returns the same run, does not enqueue a second job:
curl -X POST http://localhost:8001/v1/company-research \
  -H "Authorization: Bearer $COLLECT" -H "Content-Type: application/json" \
  -d '{"domain": "stripe.com", "request_id": "some-caller-id"}'
# -> 202, same "id" as before

# Same request_id, different domain: a conflict, not silently accepted.
curl -X POST http://localhost:8001/v1/company-research \
  -H "Authorization: Bearer $COLLECT" -H "Content-Type: application/json" \
  -d '{"domain": "other.com", "request_id": "some-caller-id"}'
# -> 409 {"error": {"code": "request_id_conflict", ...}}
```

Runs belong to the calling service (the token's subject): `request_id` is
unique per caller, and another caller's run reads as `404`. A target that is
an IP address, a non-public name (`localhost`, `*.local`, `*.internal`...),
carries credentials, or uses another scheme or a non-default port is
`422 invalid_domain` before any run exists.

A run that failed for a retryable reason (`deadline_exceeded`, `abandoned`,
`dispatch_failed`, `dispatch_lost`, `interrupted`) can be re-offered under
the same id, at most three claims per run in total:

```bash
curl -X POST -H "Authorization: Bearer $COLLECT" \
  http://localhost:8001/v1/company-research/<id>/retry
# -> 202 {"status": "pending", ...}; 409 run_not_retryable for
#    discovery_failed / unexpected_error / completed / out of attempts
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
