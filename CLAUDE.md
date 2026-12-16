# CLAUDE.md

This file defines how you work in this repository. Read it before making any
change.

## What this project is

Inroad's sourcing service: everything that fetches the outside world. One of
the repos under the `Inroad-Ai` GitHub org (`inroad-api`, `inroad-web`,
`inroad-sourcing`, `inroad-intelligence` (matching: the opportunity feed),
plus `inroad-docs` for architecture and planning docs). It is called by
`inroad-api`, and by `inroad-intelligence` for the signal feed
(`GET /v1/company-signals/feed`) only, never by the browser. The current-state architecture (services,
data flow, who owns what) is `inroad-docs`'s
`docs/architecture/system-architecture.md`; read it, and
`docs/six-month-plan.md` §13 for the service split rationale, before making a
structural decision here.

## What this service owns

Acquisition and normalization of external, public data: website and ATS
discovery, crawling, scraping, sitemap/robots.txt handling, job fetching and
normalization, public company information, hiring signals, public company
discovery, and the public people a company names on its own pages (with any
contact channel that page itself publishes; PR #8, see `docs/people/DESIGN.md`).
Apollo/Hunter contact enrichment is **not** sourcing's: `inroad-api` owns it as
a per-user overlay using the user's own keys, and its results never enter
this service. It holds no user data (no `user_id`, resume or profile). It
owns the `sourcing` Postgres schema in the shared Inroad cluster - never
another service's schema, and never reads another service's tables directly
for convenience; go through that service's API or a read-only view it
publishes.

## What this service does NOT own

Authentication, user profile/product state, application tracking, outreach
delivery, billing, Apollo/Hunter (or any vendor) contact enrichment,
candidate/company ranking (matching Stage B), recommendation scoring, or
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

**User journey pipelines** live in `app/pipelines/<journey>/`, one folder per
journey, with the same layers inside it (`api/`, `jobs/`, `db/`, ...). Code
only one journey uses stays in its folder; code others use too stays in the
layers above and is imported. One journey never imports from another. The
first is `app/pipelines/founder_customers/` (its README maps every step).
The second is `app/pipelines/people_search/` (meet people). One agreed
exception: it reuses the founder pipeline's web search, page reads and model
call helpers through a single file, `people_search/shared/founder_helpers.py`,
whose contract tests (`tests/people_search/test_founder_helpers.py`) fail on
any founder change that would break it.
Migrations stay in `alembic/versions/`.

## Company research job lifecycle (PR #2)

The first real sourcing-domain contract, proving request -> sourcing API ->
Postgres run -> Redis/arq -> sourcing worker -> run state transition ->
status API. See README for the API contract and example requests.

- **Status lifecycle:** `pending -> running -> completed` or
  `pending -> running -> failed`. A running run whose lease expired can be
  claimed again (`running -> running`, next attempt), and a caller may
  retry a run that failed for a retryable reason (`failed -> pending`,
  `POST /v1/company-research/{id}/retry`). Nothing else.
- **Ownership:** a run belongs to `caller_service`, the verified A-03 token
  subject - never a body field or header. Reads and retries filter on it;
  another caller's run is a 404. Idempotency is
  `UNIQUE (caller_service, request_id)` with `ON CONFLICT DO NOTHING`, so
  two concurrent requests race at the database and exactly one gets the
  row; the same `request_id` with a different `domain` is a `409`.
- **Claiming and fencing** (`app/db/research_run.py`, same model as
  `people_run.py`): `claim_run` is one UPDATE that takes a pending run, or a
  running one whose lease expired, increments `attempt` (the fencing token)
  and sets a two-minute lease from the database clock; at most
  `MAX_ATTEMPTS` (3) claims per run. A heartbeat renews the lease every
  30 s. Every worker write - completion with its documents/facts/evidence
  (one transaction), failure, each ATS board's ingestion transaction -
  checks `(attempt, running, lease unexpired)` in the same transaction, so
  a worker that lost the run writes nothing. Never add a write path for a
  worker that skips the claim check.
- **Recovery** (`recover_research_runs`, every 5 min): re-enqueues running
  runs whose lease expired (job id `research:{run_id}:{attempt}`, so
  concurrent sweeps enqueue once), fails runs out of attempts as
  `abandoned`, and fails runs pending over 30 min as `dispatch_lost`. It
  never creates a run.
- **Dispatch:** the run is committed before its job is enqueued. If the
  enqueue fails the run is failed `dispatch_failed` (retryable); if even
  that write fails, the sweep fails it `dispatch_lost`. A job whose run was
  already failed finds nothing to claim. No outbox: every inconsistency
  ends in a terminal, retryable state.
- **Targets:** `app/utils/domain.research_target` refuses IP literals,
  non-public names (localhost, .local, .internal...), credentials, other
  schemes and non-default ports before a run exists - on top of, never
  instead of, the fetcher's SSRF checks.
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
- **Language consistency is deterministic, no LLM:** research output stays
  in English. `SafeFetcher` sends `Accept-Language: en-US,en;q=0.9`,
  `app/discovery/locale_filter.py` drops locale-prefixed translations
  (`/de/about`) on English-default sites so they don't eat crawl slots
  (only once an `/en/` page or a mirrored path like `/de/about` next to
  `/about` proves the site uses prefixes: `/hr/benefits` alone is an
  English page), `app/extraction/planner.py`
  prefers English documents on English sites (falling back to all when a
  site has none), and prompts require English fact text while
  keeping evidence quotes verbatim. A non-English-default site is left
  untouched so fully non-English companies still produce results.

## ATS job ingestion (PR #6)

Deterministic ingestion of real job openings from the Greenhouse, Lever,
Ashby, SmartRecruiters, Workable, Recruitee, Workday and iCIMS boards a
company's own site links to. No LLM, no browser, no matching. Workday is the
one adapter that POSTs (its CXS listing API takes no GET; `SafeFetcher`'s
`json_body`, never following a redirect) and stores its data-center shard
(`wd5`) as the board's `region` and `<tenant>/<site>` as its token; iCIMS has
no public API, so its adapter parses the portal's server-rendered listing
HTML (`/jobs/search?pr=N&in_iframe=1`). Neither listing carries
descriptions, so both read each job's detail (Workday's CXS job JSON, the
iCIMS page's JobPosting JSON-LD) through `JobBoardAdapter._read_details`:
at most `max_detail_reads_per_board` (20) per scan, listing order, never a
job whose description is already stored (`DescribedJobs`, looked up per
board by the ingestion service), and in discovery only postings matching
the searched roles. Detail reads have their own run-wide allowance
(`max_total_detail_requests`), never `max_total_requests`, stop
`detail_min_remaining_seconds` before the deadline, and never fail a scan.
A job not read this scan is `detail_skipped`: its `DETAIL_COLUMNS` keep
their stored values unless the listing supplied one (`job_ingest`). Workday
links on the shared `<shard>.myworkdaysite.com/[locale/]recruiting/<tenant>/<site>`
host are the same board (verified live) and map to the same ref. Both
validation scripts probe Workday and iCIMS.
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
- **Description retention:** `clear_stale_job_descriptions` (daily cron, off
  unless `JOB_DESCRIPTION_RETENTION_ENABLED`) clears `description_text` of
  postings unseen for `JOB_DESCRIPTION_RETENTION_DAYS` (30) and resets their
  `content_hash` so an unchanged posting that reappears is rewritten with its
  text. Rows stay. Storage follows open jobs, not every job ever seen.
  `job_postings_retention_idx` (partial, on `last_seen_at` where text is
  stored; migration `c9e1f3a5b7d2`, built CONCURRENTLY) keeps the sweep an
  index scan.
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
  `research_runs` or any other table. Non-signal tables are never changed
  by signal migrations.

## Hacker News hiring posts (in progress)

Authorized scope: the monthly "Ask HN: Who is hiring?" thread as a free
third-party source of hiring claims, built in slices.
`docs/signals/DESIGN.md` section 19 is the contract. Built so far: the
pure parser (`app/signals/hn.py`), the reader
(`app/services/hn_client.py`, budgeted by `FeedBudget` and
`HnIntakePolicy`), with `scripts/measure_hn_parser.py` (offline) and
`scripts/probe_hn_intake.py` (live, by hand), and the `hn_hiring`
vocabulary plus the `signal_mentions` / `signal_identity_resolutions`
history tables (`app/db/signal_identity.py`), and the matcher
(`app/services/identity_matcher.py`, rules in
`app/signals/identity_match.py`, live `scripts/probe_hn_matching.py`), and
the recorder (`app/services/hn_ingest.py`, conversions in
`app/signals/hn_claims.py`), and the intake cron (`app/jobs/hn_intake.py`,
`app/services/hn_intake.py`, progress in `hn_hiring_threads`).
`HN_INTAKE_ENABLED` defaults to `false` and the job re-checks it on every
run. It has been validated end to end, read side included (DESIGN.md
section 19); turning it on is an operator decision, and production still
needs section 15's gates (retention, the bot page, the runtime role).
`thread_month` dating and its 45-day window live in both
`FreshnessPolicy.basis_windows` and the SQL filter: change them together.
`scripts/run_hn_intake_once.py` runs one intake by hand against
DATABASE_URL - point it at a disposable database. The cron's fixed `job_id` is what keeps it to one run
at a time: never remove it.

- Job stories (`/v0/jobstories`, "Acme (YC W25) Is Hiring ...") are read by
  their own cron (`app/jobs/hn_job_intake.py`, `app/services/hn_job_intake.py`,
  off unless `HN_JOB_INTAKE_ENABLED`) through the same recorder and matcher;
  their claims carry `hn_claims.JOB_STORY` (`hn-job-v1`) and are dated by the
  day posted. DESIGN.md section 19, "Job stories".
- Only the official API (`hacker-news.firebaseio.com`), never Algolia, in
  product code.
- Investor portfolios (DESIGN.md section 19, "Investor portfolios"): only
  investors in `app/domain/investors.py`, each added after its robots.txt
  is checked; their own pages only, never an aggregator. Facts kept:
  company name, website and first and last seen. Off unless
  `PORTFOLIO_INTAKE_ENABLED`.
- Only `whoishiring`'s "Who is hiring?" threads and their live top-level
  comments. "Who wants to be hired?" is never read, and a poster's
  username is never kept.
- A post never becomes a signal without a domain match backed by recorded
  proof. Don't guess a domain from a company name.
- A match needs the linked site to name itself as the post does: its own
  declared name, or only failing that an exact homepage-title segment.
  Never body text, never a name alone, and robots.txt is read first.
  Loosening a rule needs a live re-measurement checked by hand.
- HN signals are built only by `hn_claims.hiring_claim` from a resolved
  decision, and written through `signal_ingest.observe_source` /
  `observe_claim` - the same writes company runs use - never a parallel
  insert path. Never hold a transaction across the matcher's requests.
- `hn_hiring` is not a company-run provider: never add it to
  `SignalCollectionPolicy` or the per-company signal run.
- Mentions and resolutions are history like the other signal tables: insert
  only, a newer decision supersedes an older one, nothing is rewritten.

## Structured dossier, freshness reuse and company discovery (2026-10-24)

See `inroad-docs/docs/architecture/sourcing-migration.md` for the full
contract.

- **Dossier v2** (`GET /v1/company-research/{id}/dossier`,
  `app/services/research_dossier.py`, pure rules in
  `app/domain/research_dossier.py`): facts by category, products, leaders,
  hiring statements and the openings on the domain's linked boards (each with
  an `availability`, closed postings never returned), per-category coverage
  and `fresh_until`, generic partial failures, provider usage. Coverage
  states describe the research, never the company. `/results` stays as it was.
  Each opening also carries its `country` and the people its text names
  (`app/discovery/posting_contacts.py`: "reports to" titles, hiring
  contacts; pure, computed at read time, an email kept only on the
  company's domain). The contract fixture in `tests/contract/` is shared
  with inroad-api; change both copies together.
- **Freshness reuse:** `max_age_seconds` on `POST /v1/company-research`
  returns the caller's in-flight or recently completed run for the domain
  (`reused: true`) under a per-(caller, domain) advisory lock. 0 is a forced
  refresh. Quotas run before it either way.
- **Usage accounting:** extraction takes the run's `LLMCallBudget`; the
  persisted `llm_calls`/tokens are the budget's (every billed request).
- **Company discovery** (`/v1/company-discovery`, `discover_companies` job,
  `company_discovery_runs`): candidates from the job index first
  (`app/services/job_index.py`), then open-web search through Olostep from a
  structured, non-sensitive request. Every candidate is **proven** before it
  is returned (`app/services/candidate_proof.py`): its posting is read from
  its own ATS board through the ATS adapters (still listed, location,
  workplace type, country, visa/relocation statement), and its domain is
  shown to own the board - already associated, the board's own page names
  it, a posting links a name-matching site, or the site's home/careers page
  links or embeds the board. Unproven, closed or unreadable candidates are
  rejected, never guessed; a name search alone is never proof. It never
  fetches a hit's URL; it does fetch board pages (ATS hosts only) and the
  checked domain's home and careers pages through `SafeFetcher`, robots.txt
  first. Each proven board's scan is written to the job index with the
  discovery claim held (`discovery_source` `board_site_link` /
  `posting_link` are discovery's proofs). `refresh_job_index` (cron, off
  unless `JOB_INDEX_REFRESH_ENABLED`) re-scans proven boards. `ats_refresh` (cron, off unless `ATS_REFRESH_ENABLED`)
   probes register-lead domains by guessing slugs; it writes `ats_boards` only, never
   `domain_job_boards`, because a guessed slug can be another company's board.
  For relocation requests, proof also reads company-level visa and
  relocation statements (other postings, HN hiring headers, careers page).
  Open-web discovery (`app/services/open_web_discovery.py`, off unless
  `COMPANY_DISCOVERY_OPEN_WEB_ENABLED`, Gemini only, `DiscoveryPolicy.
  max_llm_calls` per run): for onsite requests, a search with no ATS filter
  is read by the model for the employers hiring, and a company with no ATS
  board is proven by its own careers page listing the opening
  (`careers_page_posting`). Nothing the model says is used without a quote
  found verbatim in what it was given.
  Runtime search (`app/services/runtime_search.py`, `RUNTIME_SEARCH_ENABLED`,
  on by default): when the index answers fewer than
  `RUNTIME_SEARCH_MIN_DB_RESULTS_TO_SKIP` candidates, three tracks run beside
  the queries under one deadline (`RUNTIME_SEARCH_TIMEOUT_SECONDS`): a wider
  job-index match (`app/db/runtime_search.py`), Olostep searches with no ATS
  filter under their own cap (`RUNTIME_SEARCH_MAX_OLOSTEP_CALLS`, skipped with
  no key), and register leads that already have a domain. One track failing
  or timing out costs only its candidates. All of them go through
  `CandidateProof`; nothing is returned unproven.
  `COMPANY_DISCOVERY_ENABLED` defaults to false and the job re-checks it.
  Ranking and fit to a person are not done here: that is inroad-api's
  matching Stage B.
- **UK register of licensed sponsors** (`uk_licensed_sponsors`,
  `refresh_uk_sponsor_register` cron, off unless
  `UK_SPONSOR_REGISTER_ENABLED`): an approved external source, the gov.uk
  CSV under the Open Government Licence v3.0 (attribution in
  `app/discovery/uk_sponsor_register.ATTRIBUTION`). Two fixed gov.uk hosts
  only. It names organisations, never domains: use it as a label for UK
  postings matched by name keys, never as proof of an offer or an identity.
- **Register discovery** (`register_discoveries`, one cron per source, each
  off unless its `*_INTAKE_ENABLED` flag is set and re-checked every run):
  SEC EDGAR Form D, Ireland CRO and Singapore ACRA (open-data portals),
  Canada Corporations (bulk CSV), UK Companies House (key), GitHub
  organisations (token) and Bluesky Jetstream. Each is a pure parser in
  `app/discovery/` (Bluesky: `app/signals/`), a service over `SafeFetcher`
  pinned to one host with `allowed_hosts`, and a cron with a fixed job id.
  Keyed sources pass their header through `SafeFetcher(extra_headers=)`;
  keys are `SecretStr` and never logged. A row is a lead, not a verified
  company: no domain is guessed from a name. Bluesky keeps only company
  link hosts from hiring posts, never the post text or the author, and
  writes no signal. The Y Combinator directory (weekly) reads its
  short-lived Algolia search key from the `/companies` page on every run
  (`window.AlgoliaOpts`), then queries one batch at a time because Algolia
  returns at most 1,000 hits per query. Only Active companies are kept; a
  full sync runs monthly and refreshes `raw_data` without deleting rows.
  BetaList (daily) is the one HTML scraper: it reads the
  home page's new-launch shelves, then each startup's `/visit` redirect.
  The redirect target is captured through `allow_redirect` and refused,
  so the startup's own site is never fetched; a layout change fails loudly
  (`BetalistParseError`) and stores nothing.

## Structured LLM providers

`app/domain/llm.py`'s `StructuredLLMProvider` is the only extraction seam;
every extractor calls `generate_structured(system_prompt=, source_data=,
schema=)` and never an SDK directly. Concrete providers live in `app/llm/`
and are the only modules allowed to import an LLM SDK:

- `anthropic_provider.py` (Anthropic), `gemini_provider.py` (Gemini).
- `groq_provider.py`, `modelscope_provider.py`: both OpenAI-compatible,
  built on the one `openai` SDK with a per-provider `base_url`, sharing
  `chat_completion_provider.py` for retry, truncation, budget, validation
  and error mapping. ModelScope sends `enable_thinking=false`.

`LLM_PROVIDER` (`anthropic` | `gemini` | `groq` | `modelscope`) selects one
in `app/jobs/research_company.py` (`_extraction_provider`,
`EXTRACTION_PROVIDERS`); the default stays `anthropic`. Only the selected
provider is built, so only its key is required. Keys are SecretStr and never
logged; models (`GROQ_MODEL`, `MODELSCOPE_MODEL`, like `GEMINI_MODEL`) have
no default. Every provider reserves the run's `LLMCallBudget` before each
request, enforces `LLM_MAX_OUTPUT_TOKENS`/`LLM_MAX_INPUT_TOKENS`, puts
untrusted `source_data` only in the user message, and uses tenacity as the
one retry layer (SDK retries off). Adding a provider SDK is a dependency
decision - see "Ambiguity".

## Security boundary

`/v1/company-research`, `/v1/company-discovery`, `/v1/company-people`,
`/v1/customer-searches`, `/v1/people-searches` and `/v1/company-signals` require an A-03 service token: an Ed25519-signed JWT from `inroad-api`
(`inroad-api/app/core/service_tokens.py`), verified here against public
keys in `SERVICE_AUTH_TRUSTED_ISSUERS` (`app/core/service_auth_keys.py`),
then held to `app/core/service_auth.py`'s claims policy: trusted issuer and
the subjects it may assert, audience `inroad-sourcing`, exp/nbf/iat with
30 s leeway, at most 15 minutes of lifetime, the route's caller allow-list
and its scope (`research:collect`, `research:read` - also used by
`/v1/company-discovery` - `people:collect`, `people:read`, `signals:collect`,
`signals:read`). No keys configured means every authenticated route answers
503. Never add a setting, header or ENV value that admits a request without
a verified token, and never verify against a key a token points at.
Signal collection stays disabled behind its flags and DESIGN.md section 15's
gates even though the routes now authenticate.

`GET /v1/company-signals/feed` is the one route a second service reads:
active signals across every company, oldest first by `(created_at, id)`,
with a cursor or a `since` time, for `inroad-intelligence`'s opportunity
matching (`inroad-docs` `docs/architecture/opportunity-feed.md` 3.1). Same
`signals:read` scope; `SIGNAL_READ_CALLERS` must list `inroad-intelligence`
and `SERVICE_AUTH_TRUSTED_ISSUERS` its public key. Public fields only, as
everywhere here.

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
and Ashby (PR #6, plus SmartRecruiters, Workable, Recruitee, Workday and iCIMS) exist. Company-signal collection, including first-party
news ingestion (PR #7), is built and disabled - see
"Company signals" above for its scope. First-party people collection (PR #8,
`/v1/company-people`, `docs/people/DESIGN.md`) exists and is off by default:
people a company's own site lists, their roles, and contact channels that
page publishes for them - deterministic, no LLM, no vendor. Company discovery
and Olostep gap-filling exist (see above). Still out of scope until a task
asks for them by name: **other ATS providers**, **following custom-domain or
embedded boards**, **people discovery beyond the company's own site and the
meet people search** (the people search, `/v1/people-searches`, reads public
event pages and articles found by Olostep web search; LinkedIn, other search
engines and vendors stay out), **contact enrichment** (Apollo/Hunter
stays in `inroad-api`, per user; no vendor adapter here, D1 in
`docs/people/DESIGN.md`), **contact ranking or reachability** (that is
`inroad-intelligence`'s), **browser automation** (Playwright/Selenium), **any fetch
fallback beyond the Olostep gap-filling and discovery above**,
**third-party news sources beyond PR #7's approved list and the Hacker
News hiring threads**, a **companies
table**, and **matching/ranking/outreach**.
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
Database tests run against `SOURCING_TEST_DB_NAME` (default
`inroad_sourcing_test`); point it and `REDIS_URL` (e.g. a spare Redis DB
number) at a disposable database when another stack shares the machine.
`tests/conftest.py` blanks every provider key and turns Olostep and
discovery off whatever `.env` holds, refuses any non-loopback DNS lookup or
connection, and pins `LLM_PROVIDER=anthropic` - so a missing mock fails
instead of calling a provider. Never weaken those fixtures.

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
