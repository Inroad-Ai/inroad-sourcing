<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/introlee-logo-dark.png">
    <img alt="IntroLee" src=".github/assets/introlee-logo-light.png" height="56">
  </picture>
</p>

<h3 align="center">introlee-sourcing</h3>

<p align="center">
  Public company data for IntroLee: discovery, crawling, people, signals and job boards.
</p>

<p align="center">
  <a href="https://introlee.com">introlee.com</a> ·
  <a href="https://github.com/Introlee/introlee-docs">Docs</a> ·
  <a href="https://github.com/Introlee/introlee-sourcing/issues">Issues</a> ·
  <a href="https://github.com/Introlee/introlee-api/blob/staging/CONTRIBUTING.md">Contributing</a> ·
  <a href="https://www.devweekends.com/dwosi">DWOSI</a>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-FSL--1.1--Apache--2.0-blue" alt="FSL-1.1-Apache-2.0 license"></a>
  <a href="https://github.com/Introlee/introlee-sourcing/actions/workflows/ci.yml"><img src="https://github.com/Introlee/introlee-sourcing/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <a href="https://www.devweekends.com/dwosi"><img src="https://img.shields.io/badge/part%20of-DWOSI-f2a91c" alt="Part of DWOSI"></a>
</p>


Everything that fetches the outside world. This service collects public
company data (websites, ATS job boards, news, the people a company lists on
its own site) and never holds user data: no user ids, resumes or profiles.

IntroLee lets a job seeker build a profile once; the platform then finds
companies that fit, researches each one, and drafts outreach. This repo
answers "what is publicly known about this company" for the other services.

## How it fits

```
introlee-web (Next.js) ──> introlee-api (FastAPI + arq worker) ──> introlee-sourcing (public company data)
                                     └──> introlee-intelligence (opportunity feed) ──> introlee-sourcing
```

- Only services call this one, never the browser. `introlee-api` uses every
  route; `introlee-intelligence` reads only `GET /v1/company-signals/feed`.
- Matching, ranking, outreach, auth and per-user contact enrichment
  (Apollo/Hunter, with the user's own keys) live in `introlee-api` or
  `introlee-intelligence`, not here.
- It owns the `sourcing` Postgres schema only; no reads of other services' tables.

Sibling repos: [introlee-api](https://github.com/Introlee/introlee-api),
[introlee-web](https://github.com/Introlee/introlee-web),
[introlee-intelligence](https://github.com/Introlee/introlee-intelligence),
[introlee-docs](https://github.com/Introlee/introlee-docs). The full picture
is in the
[system architecture doc](https://github.com/Introlee/introlee-docs/blob/main/docs/architecture/overview.md).

## What it does

Every collector is off by default. Flags are read at startup, can only
refuse work, and never admit a request without a verified token.

| Area | What happens | Flag(s) |
|---|---|---|
| Company research | Website discovery (homepage links, `robots.txt` sitemap lines, sitemaps), a bounded crawl of the company's own site, LLM extraction where every fact needs a verbatim evidence quote, read back as a dossier | always available; extraction needs the selected LLM provider's key |
| Olostep gap-filling | Rendered fetches and site-restricted searches for page types the crawl missed (at most `OLOSTEP_MAX_CALLS_PER_RUN`, default 4) | `OLOSTEP_COLLECTION_ENABLED` |
| ATS jobs | Openings from Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Recruitee, Workday and iCIMS boards the company's home or careers pages link to. Deterministic, no LLM | `JOB_INGESTION_ENABLED` |
| Company discovery | Candidates for a structured search (roles, keywords, locations), from the job index first, then Olostep search. Free live job searches (Workable, NHS Jobs, and Himalayas for remote jobs that are also on the employer's own board) run beside it. When the index finds few, runtime search also looks wider in the index, on the web and in register leads. Each candidate is proven through its own ATS board or careers page before it is returned | `COMPANY_DISCOVERY_ENABLED`, `COMPANY_DISCOVERY_OPEN_WEB_ENABLED` (Gemini only), `RUNTIME_SEARCH_ENABLED` (+ `RUNTIME_SEARCH_*`), `LIVE_JOB_SEARCH_ENABLED`, `HIMALAYAS_JOB_SEARCH_ENABLED` |
| People | People a company's own site lists, their roles, and contact channels that page publishes for them. No LLM, no vendor, no search engines | `PEOPLE_COLLECTION_ENABLED`, `PEOPLE_PROVIDER_FIRST_PARTY_ENABLED`, `PEOPLE_READ_ENABLED` |
| People search (meet people) | Public people for a "who to meet" brief: one model call plans Olostep web searches (and a GitHub users search, free, when it wants developers), events and articles are read, a second call lists the people they name, and code keeps a person only when the exact name and a quote are on the page. Team pages found are read first (3 in round 0, 1 in a wider round), with Olostep so pages drawn by JavaScript are read; the rest are returned as companies for `introlee-api` to read through `/v1/company-people`. At most 100 Olostep credits a round 0 search, 48 a wider round | `PEOPLE_SEARCH_ENABLED` (+ `OLOSTEP_API_KEY`) |
| Signals | Funding, acquisition, leadership change, hiring announcement, expansion, partnership, launch, layoff, from the company's own news pages and feeds plus GDELT. Rule-based, every signal marked `unverified` | `SIGNAL_COLLECTION_ENABLED`, `SIGNAL_PROVIDER_FIRST_PARTY_ENABLED`, `SIGNAL_PROVIDER_GDELT_ENABLED`, `SIGNAL_DISCOVERY_FALLBACK_ENABLED` |
| HN hiring intake | Cron every 3 hours: reads the monthly "Ask HN: Who is hiring?" thread through the official HN API, matches posts to company sites, records hiring claims as signals | `HN_INTAKE_ENABLED` |
| ATS probe | Daily: for register-lead domains, guesses the Greenhouse, Lever or Ashby slug from the domain and records the job count in `ats_boards` (a hint, not proof of ownership) | `ATS_REFRESH_ENABLED`, `ATS_REFRESH_DOMAINS_PER_RUN` |
| Job index refresh | Re-scans boards that discovery proved | `JOB_INDEX_REFRESH_ENABLED` |
| Description retention | Daily: clears description text of postings unseen for `JOB_DESCRIPTION_RETENTION_DAYS` (30) | `JOB_DESCRIPTION_RETENTION_ENABLED` |
| UK sponsor register | Daily gov.uk CSV download (Open Government Licence v3.0), used only as a "licensed to sponsor" label | `UK_SPONSOR_REGISTER_ENABLED` |
| Register discovery | Raw company leads into `register_discoveries` from SEC EDGAR Form D (weekly), Ireland CRO, Singapore ACRA, Canada Corporations and UK Companies House (monthly), GitHub organisations (weekly), US SBIR/STTR grant awards (weekly, Wednesday; these arrive with the company website), the Y Combinator directory (weekly, Wednesday; active companies only, the search key is read from the YC page on each run), BetaList new launches (daily; the website comes from each startup's BetaList visit link, which is read but never opened) and Bluesky hiring posts (every 15 minutes). Leads only: no board is looked up yet | `SEC_EDGAR_INTAKE_ENABLED`, `IRELAND_CRO_INTAKE_ENABLED`, `SINGAPORE_ACRA_INTAKE_ENABLED`, `CANADA_CORPORATIONS_INTAKE_ENABLED`, `UK_COMPANIES_HOUSE_INTAKE_ENABLED` (+ `UK_COMPANIES_HOUSE_API_KEY`), `GITHUB_ORG_INTAKE_ENABLED` (+ `GITHUB_TOKEN`), `SBIR_INTAKE_ENABLED`, `YC_INTAKE_ENABLED`, `BETALIST_INTAKE_ENABLED`, `BLUESKY_INTAKE_ENABLED`; `SEC_EDGAR_USER_AGENT` |

The worker (`arq app.jobs.worker.WorkerSettings`) runs the
`research_company`, `discover_companies`, `collect_company_people` and
`collect_company_signals` jobs, four recovery sweeps (research, signals,
people, discovery; every 5 minutes) that re-offer expired runs and fail
lost ones but never create work, and the four crons above. Research
recovery acts on every run in its database, so never point a worker at a
database whose runs are not meant to be retried.

**Paid vs free.** The web providers (Olostep, Firecrawl, Tavily, TinyFish,
Keenable) and the LLM
providers (Anthropic, Gemini, Groq, ModelScope) are metered and need this
service's own keys.

**Shared web pool.** Every journey and job gets its web searches and page
reads from one pool (`app/net/web_access.py`, `open_web`); what each journey
searches for and how it reads the results stay in the journey. Providers are
tried in the order of `WEB_SEARCH_PROVIDERS` and `WEB_READ_PROVIDERS`, and only
those able to do the call: Tavily only searches, the others search and read
pages. Each provider takes several keys (`OLOSTEP_API_KEYS`,
`FIRECRAWL_API_KEYS`, `TAVILY_API_KEYS`, `TINYFISH_API_KEYS`,
`KEENABLE_API_KEYS`, comma separated), which share that provider's pacing and
daily cap. A key out of credits
is set aside until the next UTC day and a refused key for a day, both in Redis
by a short id, never the key. A provider that is down, refused by its breaker
or out of keys passes the call to the next. A page a provider cannot read, or a
search with no results, is final unless `WEB_FALLBACK_ON_NO_RESULT=true`, which
asks one more provider. The run's call budget counts calls
on every provider; each provider has its own breaker, pacing and daily cap.
`GET /v1/web-providers` shows the counts. Greenhouse,
Lever, Ashby and the other ATS listing APIs, GDELT, the Hacker News API and
gov.uk are free public sources.

## API

Every `/v1/*` route needs a service token with the scope shown. A run
belongs to the calling service; another caller's run is a `404`. `POST`s
are idempotent per (caller, `request_id`) and return `202` immediately; the
worker does the work. `GET /health` (liveness) and `GET /ready` (Postgres
and Redis reachable) need no token.

| Route | Scope | Purpose | Gate |
|---|---|---|---|
| `POST /v1/company-research` | `research:collect` | Start a run for a domain; optional `max_age_seconds` reuses a recent run | |
| `GET /v1/company-research/{id}` | `research:read` | Run state with discovery, crawl, extraction and jobs summaries | |
| `GET /v1/company-research/{id}/results` | `research:read` | Facts with evidence and source pages (`409` until completed) | |
| `GET /v1/company-research/{id}/dossier` | `research:read` | Dossier v2: categories, leaders, openings, coverage, freshness | |
| `POST /v1/company-research/{id}/retry` | `research:collect` | Re-offer a run that failed for a retryable reason | |
| `POST /v1/company-discovery` | `research:collect` | Start a discovery run | `COMPANY_DISCOVERY_ENABLED` |
| `GET /v1/company-discovery/{id}` | `research:read` | Candidates with evidence and confidence | |
| `POST /v1/people-searches` | `research:collect` | Start a people search: `who`, `why`, `where`, `round` (0 to 2, with the plan for 1 and 2). No user id, no email address | `PEOPLE_SEARCH_ENABLED` |
| `GET /v1/people-searches/{id}` | `research:read` | Plan, people with their source pages and quotes, companies, removed counts, usage | |
| `POST /v1/company-people/runs` | `people:collect` | Start a people run for a domain | people collection + first-party flags |
| `GET /v1/company-people/runs/{id}` | `people:collect` | Run state, no personal data | people collection flag |
| `GET /v1/company-people?domain=` | `people:read` | People the site lists, roles, published channels, provenance | `PEOPLE_READ_ENABLED` |
| `POST /v1/company-signals` | `signals:collect` | Start a signal run | signal collection + at least one provider |
| `GET /v1/company-signals/runs/{id}` | `signals:collect` | Run with per-provider summary | |
| `GET /v1/company-signals?domain=` | `signals:read` | One company's signals, newest first, with coverage | |
| `GET /v1/company-signals/feed` | `signals:read` | Active signals across all companies, oldest first, cursor-paged | |
| `GET /admin/v1/status`, `/jobs`, `/runs`, `/sources`, `/companies`, `/companies/{domain}` | `admin:read` | The admin panel's read-only view: queue, jobs, runs, why runs failed, every source with its last runs (`intake_runs`), and what is held for a company. Caller `inroad-admin` only | |

A closed gate answers `503`. The dossier contract fixture in
`tests/contract/` is shared with `introlee-api`; change both copies together.

### Service auth

Tokens are Ed25519-signed JWTs from `inroad-api`: audience
`introlee-sourcing`, lifetime at most 15 minutes, carrying the route's scope.
This service verifies them against the public keys in
`SERVICE_AUTH_TRUSTED_ISSUERS` (JSON shape in `.env.example`). With that
empty, every `/v1/*` route answers `503 service_auth_unavailable`; a
malformed value stops the process at startup. The caller must also be on
the route's allow-list (`RESEARCH_COLLECT_CALLERS`, `RESEARCH_READ_CALLERS`,
`PEOPLE_COLLECT_CALLERS`, `PEOPLE_READ_CALLERS`, `SIGNAL_COLLECT_CALLERS`,
`SIGNAL_READ_CALLERS`; empty refuses everyone) and within its per-caller
Redis quota (`429 quota_exceeded`, `503` if Redis is down). All of this
happens before the body is read or the database touched. Generate a
keypair with `uv run python scripts/generate_service_keypair.py` in
`introlee-api`. Keep this service on a private network anyway.

The `/admin/v1/*` routes accept only the caller `inroad-admin`, which signs
with its own key. To open them, add a second entry to
`SERVICE_AUTH_TRUSTED_ISSUERS` with issuer `inroad-admin`, subjects
`["inroad-admin"]` and its public key. Never list `inroad-admin` under another
issuer's subjects. Without the entry these routes answer `401`.

## Crawling and data policy

- **Identity.** `SafeFetcher` sends
  `User-Agent: IntroLeeSourcingBot/1.0 (+https://github.com/Introlee/introlee-sourcing#crawling-and-data-policy)`,
  which links to this section; robots rules are matched against
  `IntroLeeSourcingBot` (`app/net/identity.py`). To keep the bot off your site,
  disallow `IntroLeeSourcingBot` (or `*`) in your `robots.txt`.
- **robots.txt status codes (RFC 9309).** A 2xx `robots.txt` is parsed with
  protego (user-agent groups, Allow/Disallow longest match, `*` and `$`). A
  4xx other than 429 means no restrictions. A 5xx, a 429 or a network
  failure means the rules are unknown, so the site is not fetched
  (`app/discovery/robots_policy.py`).
- **Website discovery** reads the domain's `robots.txt` before its homepage,
  checks same-host redirect hops against it, and reads the landing host's
  `robots.txt` too when the homepage redirects to another host. A homepage
  it disallows is not fetched and the run fails. Sitemaps on that host are
  skipped when disallowed.
- **Research crawl.** Every page is checked against `robots.txt` before it
  is fetched. `Crawl-delay` is honoured: requests to the host become serial,
  spaced by the delay. A site asking for more than 10 seconds is not crawled.
  Otherwise politeness is a per-host concurrency of 3 plus the per-run limits
  (30 pages, 60 requests, depth 2, 60 seconds; `app/domain/website_crawl.py`).
- **Stricter paths.** People collection reads `robots.txt` first and treats
  no answer as a full disallow. Olostep gap-filling and HN matching check
  `robots.txt` before fetching a page. Signal pages honour `noindex`,
  `noarchive`, `nosnippet` and `nofollow` from meta robots and
  `X-Robots-Tag`. The signal discovery fallback goes through website
  discovery, so it follows the rules above; it stays off by default.
- **Network safety.** Website and ATS traffic goes through `SafeFetcher`
  (`app/net/fetcher.py`): every resolved IP is checked against private,
  loopback, link-local and metadata ranges before connecting, redirects
  are followed manually and revalidated per hop, and response sizes are
  capped while streaming. Only the company's own host is crawled; ATS
  adapters talk to fixed provider hosts only.
- **People data.** Only what a company's own site publishes about its
  people, with the page it came from. No LinkedIn, search engines or
  enrichment vendors, and profile URLs are never fetched. Turning on any
  people flag requires an explicit `ENV` and a valid
  `PEOPLE_SUPPRESSION_KEYS` keyring, or the process refuses to start.
- **Suppression, erasure, retention.** A keyed (HMAC) suppression ledger
  stops suppressed people or domains from being collected again. Erasure
  and retention purge are database functions (`app/db/people_privacy.py`);
  retention windows (`app/domain/people_retention.py`, 90 days for
  observations) are provisional. See the sourcing architecture page in introlee-docs.

## Tech stack

- Python 3.11+ (Docker image and CI use 3.12), managed with
  [uv](https://docs.astral.sh/uv/)
- FastAPI 0.142, Uvicorn 0.54, Pydantic 2.13, pydantic-settings
- PostgreSQL 15 via SQLAlchemy 2.1 (async) + asyncpg 0.31, Alembic 1.20
- Redis 7 + arq 0.28 for jobs, quotas and rate gates
- httpx 0.28 behind a custom SSRF-safe transport; BeautifulSoup, defusedxml,
  tldextract, protego for parsing
- LLM SDKs: `anthropic`, `google-genai`, `openai` (for Groq and ModelScope),
  tenacity for retries
- pytest + pytest-asyncio, Ruff, mypy (versions from `uv.lock`)

## Getting started

### Setup

Needs Python 3.11+, uv, and Docker (or your own Postgres 15 and Redis 7).

```bash
uv sync
cp .env.example .env
docker compose up -d        # Postgres + Redis on 127.0.0.1:5432 / :6379
uv run alembic upgrade head
```

`docker-compose.yml` uses the same ports as `introlee-api`'s compose file, so
run one at a time.

### Configuration

`.env.example` documents every variable. To boot you need:

- `DATABASE_URL` (asyncpg URL; may be empty only when `ENV=development`)
- `REDIS_URL` (default `redis://localhost:6379`)
- `ARQ_QUEUE_NAME` (default `arq:sourcing`; arq's shared `arq:queue` is refused)
- `SERVICE_AUTH_TRUSTED_ISSUERS` plus the caller allow-lists, if you want
  `/v1/*` to answer anything other than `503`
- `LLM_PROVIDER` (`anthropic` default, `gemini`, `groq`, `modelscope`) and
  that provider's key for real extraction. `GEMINI_MODEL`, `GROQ_MODEL` and
  `MODELSCOPE_MODEL` have no default.

Then turn on the collectors you need with the flags in
[What it does](#what-it-does). `SIGNAL_DISCOVERY_FALLBACK_ENABLED`,
`SIGNAL_COLLECT_CALLERS` and `SIGNAL_READ_CALLERS` exist in
`app/core/settings.py` but are not in `.env.example`.

### Run

The API and worker are separate processes; the API never starts the worker.

```bash
uv run uvicorn app.main:app --reload --port 8001   # API
uv run arq app.jobs.worker.WorkerSettings          # worker, second terminal
```

For local work without paid keys, `scripts/run_dev_worker.py` runs a
bounded worker (10 pages, 20 requests per crawl):

```bash
uv run python scripts/run_dev_worker.py --profile dev --extraction stub --mock-olostep
```

- `--extraction stub` (default) uses a stub model; `fixture` writes one
  `[fixture]` fact per page quoting it verbatim so the evidence check still
  runs; `gemini` uses real Gemini, capped by `--max-llm-calls` (40).
- `--mock-olostep` replaces Olostep with a network-free mock.
- Each profile (`dev`, `acceptance`, `validation`) pins a local database
  name, Redis DB number and queue (`PROFILES` in the script); the worker
  refuses to start if `DATABASE_URL`, `REDIS_URL` or `ARQ_QUEUE_NAME` do not
  match, if the database is not on localhost, or if a flag outside its
  allowed set (GDELT, the signal discovery fallback) is on.

The research crawl still fetches real websites in these modes.

Docker: `docker build -t introlee-sourcing .` builds one image; it runs the
API on port 8001 by default (`$PORT` is honoured), and
`--entrypoint arq introlee-sourcing app.jobs.worker.WorkerSettings` runs the
worker.

### Tests

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run mypy app
```

Tests need Postgres and Redis (`DATABASE_URL`, `REDIS_URL` set). The suite
creates and migrates its own database, `SOURCING_TEST_DB_NAME` (default
`inroad_sourcing_test`), and rolls back each test.
`tests/conftest.py` blanks every provider key, turns Olostep and discovery
off, pins `LLM_PROVIDER=anthropic`, and refuses any non-loopback DNS lookup
or connection, so a missing mock fails instead of calling a paid API.

If another stack shares your Postgres or Redis, give the run its own test
database and a spare Redis DB:

```bash
SOURCING_TEST_DB_NAME=inroad_sourcing_mytest REDIS_URL=redis://localhost:6379/14 uv run pytest
```

Four tests create and drop fixed-name scratch databases (and, for
`test_people_roles.py`, database roles, which needs a superuser
connection) on whatever server `DATABASE_URL` points at:
`tests/test_people_migration.py`, `tests/test_people_roles.py`,
`tests/test_research_run_migrations.py`, `tests/test_signal_migration.py`.
Run them only against a disposable Postgres you own, such as the compose
one. On a shared server, skip them with `--ignore=tests/<file>` for each.

## Project structure

```
app/
  api/         HTTP routers only: parse, call a service, respond
  ats/         ATS provider adapters, board detection, completeness rules
  core/        settings, logging, database, Redis, service auth, quotas, rate gate
  crawl/       controlled crawler, crawl planner, content cleaning
  db/          the only layer that touches Postgres
  discovery/   URL, robots, sitemap and HTML parsing; scope, classification, selection
  domain/      pure types and policies (no SQLAlchemy, httpx or Pydantic)
  extraction/  extraction planner, prompts, schemas
  jobs/        arq jobs, crons and the worker entrypoint
  llm/         LLM provider implementations, the only SDK importers
  models/      SQLAlchemy models, all in the `sourcing` schema
  net/         SafeFetcher, SSRF-safe transport, the web provider pool and clients, crawler identity
  people/      pure people-page extraction and scope rules
  schemas/     Pydantic request/response models
  services/    business logic and orchestration
  signals/     pure signal parsing and classification, HN parsing, identity matching
  utils/       small pure helpers (domain normalization, countries, timing)
alembic/       migrations
scripts/       dev worker, one-off research runner, provider validation and probes
tests/         pytest suite; tests/contract/ holds the shared dossier fixture
```

## Docs

- [Sourcing architecture](https://github.com/Introlee/introlee-docs/blob/main/docs/architecture/services/sourcing.md):
  how sourcing works, people and signals collection, privacy rules, retention,
  and the gates before signal collection can be enabled
- [Data sources](https://github.com/Introlee/introlee-docs/blob/main/docs/architecture/data-sources.md):
  every public source sourcing reads
- [Crawler policy](https://github.com/Introlee/introlee-docs/blob/main/docs/policies/crawler.md)

## Known gaps

- `Crawl-delay` is honoured by the research crawl only. People, signal and
  discovery requests are a handful per site and are not paced by it.
- The user agent points to this README; there is no dedicated bot page on an
  IntroLee domain yet.
- Every ATS completeness capability in `app/ats/capabilities.py` is
  `False`, so jobs are added and refreshed but never closed.
- No jobs read endpoint; openings are only exposed through the dossier.
- People erasure and retention purge have no route or cron yet, and the
  retention windows are provisional.
- Signal collection must not be enabled before the gates in
  the sourcing architecture page are met, above all a DML-only runtime
  database role separate from the migration role.
- A narrow DNS-rebinding window remains between resolution and connect.

## Contributing

The shared guide for all IntroLee repos is
[introlee-api's CONTRIBUTING.md](https://github.com/Introlee/introlee-api/blob/staging/CONTRIBUTING.md).
Issues labelled `good first issue` are a good place to start. Run the tests,
Ruff and mypy before opening a PR; CI runs the same.

## Security

Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).
Do not open a public issue.

## License

IntroLee is source-available, not open source. The code is licensed under the [Functional Source License, Version 1.1, Apache 2.0 Future License](LICENSE) (FSL-1.1-Apache-2.0). You may read, run, modify and contribute to it for any purpose except a Competing Use, meaning a commercial product or service that substitutes for IntroLee. Two years after each release, that release becomes available under Apache-2.0.

The IntroLee name and logo are not covered by the license: see [TRADEMARKS.md](TRADEMARKS.md). Dependency licenses are listed in [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md). Please read the [Code of Conduct](CODE_OF_CONDUCT.md) before contributing.

---

<p align="center">
  <a href="https://www.devweekends.com/dwosi">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://www.devweekends.com/brand/dw-wordmark-white.png">
      <img alt="Dev Weekends" src="https://www.devweekends.com/brand/dw-wordmark-black.png" height="32">
    </picture>
  </a>
</p>

<p align="center">
  <strong>IntroLee is part of <a href="https://www.devweekends.com/dwosi">DWOSI</a>, the Dev Weekends Open Source Initiative.</strong><br>
  DWOSI is an initiative of <a href="https://devweekends.com/">Dev Weekends</a>. Free and open to every contributor.
</p>

<p align="center">
  <a href="https://devweekends.com/">Website</a> ·
  <a href="https://www.devweekends.com/dwosi">DWOSI</a> ·
  <a href="https://www.linkedin.com/company/devweekends/">LinkedIn</a> ·
  <a href="https://www.instagram.com/devweekends">Instagram</a> ·
  <a href="https://www.youtube.com/@devweekends">YouTube</a> ·
  <a href="https://discord.gg/Cy7Rgkf4Up">Discord</a>
</p>

<p align="center">
  Maintained by <strong>Abdul Moiz</strong> ·
  <a href="https://github.com/Abdul-Moiz31">GitHub</a> ·
  <a href="https://www.linkedin.com/in/im-abdulmoiz/">LinkedIn</a> ·
  <a href="https://medium.com/@iam-abdulmoiz">Medium</a> ·
  <a href="https://iamabdul-moiz.vercel.app/">Portfolio</a><br>
  <a href="mailto:abdul.moiz@devweekends.com">abdul.moiz@devweekends.com</a> ·
  <a href="mailto:abdulmoiz3140@gmail.com">abdulmoiz3140@gmail.com</a>
</p>
