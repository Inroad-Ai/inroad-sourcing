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
- `domain/` — pure domain types (dataclasses, enums, policy objects) with
  no SQLAlchemy, no httpx, no Pydantic. `app/domain/website_discovery.py`'s
  `WebsiteDiscoveryResult` is the first example - it has to stay
  serializable and reusable (e.g. by a future crawler) without dragging in
  persistence or transport concerns.
- `net/` — the network boundary. `SafeFetcher` is the only thing allowed
  to call `httpx` for discovery traffic; `ssrf.py`/`backend.py` are the
  only place a raw socket gets opened. Nothing outside `net/` should need
  to import `httpx` or `httpcore` directly.
- `discovery/` — parsing and policy components (URL normalization, scope
  policy, HTML/robots/sitemap parsing, classification, prioritization,
  selection), each one a single responsibility and independently unit
  testable. These components don't call the network themselves - they're
  called by a `services/` orchestrator that owns the `SafeFetcher`.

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
- **PR #3 replaced the placeholder** with real website discovery (see
  the next section). A completed run now means discovery finished, not
  that a full company dossier exists. Don't let a future PR quietly
  redefine "completed" again without updating this file and the README.

## Website discovery (PR #3)

The first real research step: given a run's `domain`, discover and
prioritize useful first-party company URLs from the homepage's own links,
`robots.txt`, and sitemaps. No recursive crawling, no ATS calls, no LLM,
no browser automation - see README's "Website discovery" section for the
full behavioral contract (sources, security model, limits/partial
results, scope policy, classification/priority).

- **Layering is load-bearing, don't collapse it:**
  `app/jobs/research_company.py` (thin, claims the run and delegates) ->
  `app/services/company_research.py` (orchestration seam for future
  research steps) -> `app/services/website_discovery.py` (the actual
  pipeline) -> `app/discovery/*` (parsing/policy components, each one
  responsibility) -> `app/net/fetcher.py`'s `SafeFetcher` (the only module
  that calls `httpx` for discovery traffic). Don't add discovery logic
  directly to the arq job, and don't call `httpx` from anywhere except
  `SafeFetcher` - that's what keeps SSRF protection, timeouts, and the
  request budget impossible to accidentally bypass.
- **SSRF protection is centralized and not optional:**
  `app/net/backend.py`'s `SSRFSafeNetworkBackend` resolves and validates
  every hostname before connecting (`app/net/ssrf.py`), including on
  every redirect hop - never add a second HTTP client or transport that
  bypasses it. Don't weaken TLS verification to work around a certificate
  issue; fix the actual cause.
- **The request/time budget is one object, not scattered counters:**
  `app/domain/budget.py`'s `DiscoveryBudget` is threaded through every
  component that makes a request or examines a URL. A new discovery
  source must consume this budget, not add its own ad-hoc limit.
- **Persistence:** `sourcing.research_runs.discovery_result` (a nullable
  JSONB column, migration `67e0baeb7a23`) holds the serialized
  `WebsiteDiscoveryResult`, versioned via a `schema_version` field
  (`app/db/discovery_result.py` owns the `to_dict`/`from_dict` boundary -
  the domain dataclasses in `app/domain/website_discovery.py` never touch
  JSON directly). No separate discovery-results table exists yet; don't
  add one speculatively ahead of a PR that actually needs it (e.g.
  storing multiple snapshots over time).
- **Scope policy:** only `SiteScope.ROOT_SITE` candidates are ever
  fetched. `SAME_ORGANIZATION_SUBDOMAIN` and `EXTERNAL` candidates are
  recorded (useful for a future ATS-detection PR) but must never be
  fetched from this service in this PR - don't "helpfully" start crawling
  a discovered `careers.company.com` link without a deliberate decision
  to extend scope.

## ATS job ingestion (PR #6)

Deterministic ingestion of real job openings from the Greenhouse, Lever and
Ashby boards a company's own site links to. No LLM, no browser, no matching.
Off unless `JOB_INGESTION_ENABLED=true`. See README's "Job ingestion".

- **Layering:** crawl (`app/services/website_crawl.py`) reads board links off
  the HTML it fetched (`app/ats/references.py`, pure) ->
  `app/services/job_ingestion.py` (selects boards, shared budget/deadline,
  never raises) -> `app/ats/*` provider adapters (template method in
  `base.py`; a provider supplies hosts, URL, entry id and normalization) ->
  `SafeFetcher`. Adapters never import an HTTP client (a test enforces it)
  and never fetch a URL taken from provider data - stored job URLs are
  inert data.
- **Identity:** a *board* `(provider, region, board_token_key)` is the
  stable parent of its jobs; a job is `(board_id, external_id)`. There is
  deliberately no companies table. Board links are only read from home and
  careers/jobs pages (`app/ats/references.py` documents why): other pages
  routinely link to partners and customers. `domain_job_boards` is the durable
  domain <-> board association; it is written on positive discovery and never
  removed because a later crawl failed to rediscover it. Token case is
  preserved: `board_key()` is the identity function until a provider is
  *verified* case-insensitive - changing it needs a migration that merges
  duplicate boards.
- **Closing a job is the dangerous operation.** A job closes only after two
  absences from `COMPLETE` scans at least an hour apart. `COMPLETE` needs
  positive proof the whole listing arrived (`app/ats/completeness.py`);
  anything uncertain is `INCOMPLETE`, which refreshes the jobs it saw and
  never counts an absence. Every flag in `app/ats/capabilities.py` is
  `False` until verified with `scripts/validate_ats_provider.py` against real
  boards and the result recorded - so with the defaults **nothing ever
  closes**. Do not flip a flag without that evidence.
- **Stale scans:** scans can commit out of order. All ordering uses a scan's
  `observed_at` (when it began), never a write time. The invariant
  (`app/db/job_ingest.py`'s docstring has the full rules): a job is closed
  only if two `COMPLETE` scans at least an hour apart both lack it and were
  both observed after its latest sighting in any scan. The *outcome* is not
  order-independent - which absences count is anchored to the board's last
  counted scan, so closure may land earlier or later depending on commit
  order - but no order produces an unsupported closure.
  `apply_board_scan` takes `observed_at` explicitly so tests can simulate
  any order.
- **Persistence boundary:** job ingestion commits independently of the
  research run - one transaction per board through the sink in
  `app/jobs/job_scan_sink.py` - so an extraction failure cannot discard
  ingested jobs and a job-persistence failure can never fail a run. The
  outcome is reported in `research_runs.jobs_summary`, also on failed runs.
  Each board's transaction sets transaction-local `lock_timeout` (10 s) and
  `statement_timeout` (30 s) (`PersistencePolicy`): a timeout is a controlled
  `persist_failed` with a `persistence_error` code, nothing is written, and
  the next delivery just applies. Never log a database exception's text or
  traceback on this path - SQLAlchemy/Postgres echo bound parameters, i.e.
  scraped descriptions; `app/db/persist_error.py` reduces an error to a code,
  the exception class and the SQLSTATE, and that is all that is logged.
- **Descriptions:** `NormalizedJob.description_text=None` means the provider
  has no description and clears the stored one; `description_skipped=True`
  means the scan's HTML budget ran out before it could be read, so the stored
  text is kept (other fields still update). Keep the two distinct.
  Greenhouse sends `content` entity-escaped (`&lt;p&gt;...`); the Greenhouse
  adapter unescapes it (`normalize.unescape_markup`) so it is parsed as HTML -
  which also means it now counts against the HTML budget.
- **Network:** adapters pass `allowed_hosts` to `SafeFetcher.fetch` - exact
  host, https, port 443, validated on every redirect hop, on top of (never
  instead of) the DNS/IP checks. Hosts are constants in the adapters, never
  data.
- **Scope:** custom-domain boards, embeds, and `SAME_ORGANIZATION_SUBDOMAIN`
  pages are not followed; that would extend crawl scope. A jobs read
  endpoint is deferred until a consumer exists.

## Company signals (PR #7 - built, collection disabled)

Authorized scope: evidence-backed company signals (funding, acquisition,
leadership change, explicit hiring announcement, expansion, partnership,
product launch, layoff) from first-party news/press/blog pages and feeds,
with GDELT as an experimental provider that stays disabled until validated.
`docs/signals/DESIGN.md` is the contract - read it before changing anything
under `app/domain/signal*`, `app/db/signal*`, `app/models/*signal*` or the
signal migrations. Stages land one at a time; Stage 1 (domain), Stage 2
(persistence), Stage 3 (the first-party provider,
`app/services/first_party_signals.py` + `app/signals/`), Stage 4 (the
GDELT provider, `app/services/gdelt_signals.py`, and the Redis rate gate,
`app/core/rate_gate.py`), Stage 5 (orchestration,
`app/services/company_signals.py`; the `collect_company_signals` job and
`recover_signal_runs` sweep; `/v1/company-signals`) and Stage 6 (validation
tooling in `scripts/validate_signal_provider.py` /
`validate_gdelt_offline.py`, the audit fixes, `docs/signals/validation/`)
exist. GDELT is
experimental and disabled; never fetch a URL from a GDELT record, and never
let a gated provider make a request that skips the gate (no retries or
redirects inside one fetch). `SIGNAL_COLLECTION_ENABLED` and both
`SIGNAL_PROVIDER_*_ENABLED` flags default to `false` and stay that way
until DESIGN.md section 15's gates are recorded; the job re-checks them at
run time, so never rely on the API's 503 alone. Each provider persists in
its own transaction - never wrap two providers in one. The providers are
the only signal code that fetches; everything in `app/signals/` is pure (a
test enforces no network imports).

- **Not in scope:** LLM extraction, ATS-derived hiring signals (a job board
  existing is never a hiring signal), SEC Form D, Google News, paid APIs,
  cross-source event merging, and any scoring or ranking (that is
  `inroad-intelligence`'s). No change to `inroad-api`, `inroad-web`, the
  research pipeline (`research_company` -> `CompanyResearchService`) or ATS
  ingestion.
- **Nothing is "verified".** `claim_source`, `evidence_check` and
  `independent_verification` are separate; the last is always
  `unverified` (the contract and a CHECK constraint both reject anything
  else). A publication or provider-seen date is never an event date.
- **One request ceiling.** `SignalCollectionPolicy.max_total_requests` (40)
  bounds every network request a run makes, including the discovery
  fallback, which is reserved from the budget before it runs
  (`ScopedSignalBudget.reserve`). Don't add a request path outside it.
- **Writes are fenced.** Every batch goes through
  `app/db/signal_ingest.apply_signal_batch`, which locks the
  `(domain, provider)` state row and checks the lease's epoch and expiry
  before writing anything. Never write signal tables any other way.
- **History is append-only.** Revisions, evidence, status events,
  absences and attempts are guarded by `sourcing.signal_history_guard()`
  triggers and RESTRICT foreign keys; the head tables (`company_signals`,
  `signal_source_items`) by `signal_head_guard()` (identity columns fixed,
  observation windows only widen); all of them refuse TRUNCATE. Invalidate,
  never delete. A new column a head table should never rewrite goes in its
  guard's `fixed:` list (a migration). There is no
  session-variable bypass (anyone could set one); purging needs a privileged
  `SET session_replication_role = replica`, for
  retention tooling and test cleanup - application code never sets it.
- **The company's site is its domain.** First-party collection never
  follows a homepage redirect to another host, fetches only the host whose
  robots.txt it read, checks robots on every redirect hop, and takes the
  company's names from its homepage only. Don't loosen any of these for
  coverage without an explicit decision - each one closed a misattribution.
- **Logs never carry exception text.** On signal paths use
  `app.core.logging.exception_fields(exc)` (class and code location), never
  `logger.exception` - messages echo URLs, SQL parameters and page text.
- **Classifier changes** bump `SIGNAL_CLASSIFIER_VERSION` and come with
  negative tests; precision beats recall.
- **Enabling collection has mandatory gates** (`docs/signals/DESIGN.md`
  section 15.3: role separation, retention/licensing, human-reviewed
  validation, the bot page, Redis, access control on the endpoint, and the
  discovery fallback honoring robots.txt for sitemaps). Above all: production must run the app as a DML-only
  runtime role, separate from the migration/owner role - until then the
  history guard does not protect against a compromised app credential. Do
  not add a collection flag that defaults to on, and do not change database
  roles or credentials as part of this PR.
- **Signal tables reference only each other.** No foreign key into
  `research_runs` or any other table, and no change to existing tables.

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

Website discovery (PR #3), controlled crawling (PR #4), structured LLM
extraction with evidence (PR #5) and ATS job ingestion for Greenhouse, Lever
and Ashby (PR #6) exist. Company-signal collection, including first-party
news ingestion (PR #7), is built and disabled - see
"Company signals" above for its scope. Still out of scope until a task asks
for them by name: **other ATS providers**, **following custom-domain or
embedded boards**, **people/contact discovery**, **contact enrichment**
(Apollo/Hunter), **browser automation** (Playwright/Selenium), **Olostep or
any other fetch fallback**, **third-party news sources beyond PR #7's
approved list**, a **companies table**, and **matching/ranking/outreach**.
Don't get ahead of the task.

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
