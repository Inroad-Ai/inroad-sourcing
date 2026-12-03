# Company signals (PR #7) - design

Status: **Stages 1-5 built: domain contracts, persistence, the first-party
provider, the GDELT provider with its Redis rate gate, and the
orchestration, arq job and API (section 18).** Every signal flag defaults
to `false`, so the API refuses new runs and the job collects nothing. No
collection runs anywhere until each provider has been validated against
real sources and the gates in section 15 are recorded. Hacker News hiring
posts, the first free third-party source, are being added in slices
(section 19).

This document is the contract for PR #7. Where code and this document
disagree, one of them has a bug - fix whichever is wrong, don't let them
drift.

## 1. What PR #7 is, and is not

Collect evidence-backed **company signals** - funding, acquisitions,
leadership changes, explicit hiring announcements, expansion, partnerships,
product launches, layoffs - from legitimate public sources, normalize them,
deduplicate them at the source level, persist them with full provenance,
and serve them with **computed** freshness.

Not in PR #7 (each needs its own decision later):

- LLM extraction or classification. Classification is deterministic rules.
- ATS-derived hiring signals (velocity, new department). `job_postings.
  first_seen_at` is when *we* first saw a job, not when it was posted, and
  no ATS closure capability is verified, so "new roles" would be
  unreliable. **A job board existing is never a hiring signal.**
- SEC EDGAR Form D, Google News RSS, Hacker News, any paid API.
- Cross-source event merging (section 7).
- Scoring, ranking, "signal strength", recency decay. That is
  `inroad-intelligence`'s job; sourcing reports facts and their provenance.
- Any change to `inroad-api`, `inroad-web`, the research pipeline
  (`research_company` -> `CompanyResearchService`), the ATS code or any ATS
  capability flag.

## 2. Repository facts this design relies on (verified)

- `SafeFetcher` (`app/net/fetcher.py`) is the only HTTP client. SSRF checks
  run at connect time on every hop, `allowed_hosts` pins exact https hosts,
  bodies are size-capped while streaming, and it retries 502/503/504 and
  network errors up to twice **with no backoff**. Every attempt, including
  retries, calls `budget.consume_request()`.
- `SafeFetcher` only converts the discovery budget's `BudgetExceededError`
  into a `FetchError`. Any other budget's error propagates unchanged, which
  is how `JobBoardBudgetExceededError` already reaches the ATS adapters.
  `SignalBudgetExceededError` follows that pattern.
- `FetchedResponse` keeps `etag`/`last_modified` and (since the Stage 3
  safety checks) every `X-Robots-Tag` value, but no other headers, and
  `fetch()` cannot send request headers - so conditional GET is not
  available without extending `app/net` (deferred).
- `WebsiteDiscoveryService(policy=...)` accepts a custom `DiscoveryPolicy`
  and creates its own `DiscoveryBudget`; it cannot be charged against
  another budget without modifying it, and this PR does not modify it. It
  reports `stats.requests_made = budget.requests_made`, i.e. every attempt
  and redirect hop its budget charged - which is what makes reserving and
  settling its requests from the signal budget exact (section 13).
- `research_runs.discovery_result` holds a versioned
  `WebsiteDiscoveryResult`; `app/db/discovery_result.from_dict` rejects any
  other `schema_version`.
- Discovery classifies `NEWS`/`PRESS`/`BLOG` pages and keeps at most 5 per
  category. The homepage parser does not read `<link rel="alternate">`
  feeds, and the content cleaner extracts no dates or JSON-LD.
- `RobotsPolicy` treats a missing **or unreachable** robots.txt as allow-all
  (documented in `app/discovery/robots_policy.py`). RFC 9309 says an
  unreachable robots.txt (5xx / network failure) means complete disallow.
  Signals use the RFC behavior (section 8); the crawler is not changed.
- PR #6 serializes writers by get-or-create of a parent row plus `SELECT ...
  FOR UPDATE` (`_lock_board`), bounds waits with transaction-local
  `lock_timeout`/`statement_timeout`, clamps worker timestamps to the DB
  clock (`clock_timestamp()`), and reduces DB errors to a closed code
  (`app/db/persist_error.py`) because error text can echo row data.
- `claim_run` is an atomic `pending -> running` update with no takeover: a
  worker that dies leaves a run `running` forever. Signals must not let
  such a run block future collection (section 11, leases).
- There is no cross-run or cross-worker rate limiter anywhere. Redis is
  available (arq), via `app/core/redis.py`.
- There is no companies table, deliberately. Identity is the normalized
  domain (`app/utils/domain.normalize_domain`), as in `domain_job_boards`.
- `tests/test_migration_schema.py` hard-codes the list of sourcing tables
  that must not appear in `public`; a new migration must extend it.

## 3. Invariants

These are the rules every later stage must keep. Each has a test or will
get one in the stage that implements it.

1. **Disabled by default.** No signal request leaves this process unless
   the global flag and that provider's flag are both on. GDELT is
   experimental and stays off until validated (section 6).
2. **No signal without an established participant.** Publishing an
   article, or being mentioned in one, is not enough (section 5).
3. **No claim is ever "verified".** Who makes the claim, whether we checked
   the evidence against content we fetched, and independent verification
   are three separate fields. Independent verification is always
   `unverified` in this schema version, and the contract rejects anything
   else.
4. **No event date without evidence.** `event_date`, `published_at`,
   `provider_seen_at` and `observed_at` are separate. Publication and
   provider-seen dates are never copied into `event_date`; an event date
   exists only with a dating phrase from the source (section 8).
5. **Nothing old, undated or unchecked looks current.** Currency is
   computed at read time from explicit dates, lifecycle state and the
   evidence check; the default is "not current" whenever anything is
   unknown (section 10).
6. **Source-level deduplication only.** A signal is one claim from one
   source item. Two articles about the same event are two signals.
7. **History is never silently deleted.** Signals, revisions, evidence and
   status changes are append-or-update; invalidation is a state change
   with a reason and an audit row. Excerpt *text* may be purged for
   retention, leaving its hash and provenance (section 9).
8. **A failed collection is never a successful empty result.** Per-provider
   outcomes and the run's collection status say exactly what was looked
   at and what failed (section 12).
9. **Every request is budgeted** per run (company), per provider and per
   host, and every gated provider request goes through the shared rate
   gate first. If the gate is unavailable, the provider does not run.
10. **Provider data is inert.** No URL taken from a feed, page or provider
    response is fetched unless it independently passes the first-party
    scope check and robots policy; third-party article URLs are never
    fetched.
11. **Order-safe persistence.** Observations are ordered by `observed_at`
    (clamped to the DB clock), never commit time; a late, older observation
    can never overwrite newer state or reverse a later transition.
12. **Safe logging.** Logs carry counts, codes, providers and hosts - never
    article text, excerpts, full provider URLs, or database error text.

## 4. Taxonomy

| `signal_type` | Meaning | `claim_role` | Currency window |
|---|---|---|---|
| `funding` | A financing the company states or is reported to have closed (equity round, debt, grant, IPO) | - | 180 d |
| `acquisition` | The company acquired, or was acquired by, another entity | `acquirer` / `acquired` (required) | 365 d |
| `leadership_change` | An executive joined or departed | `joined` / `departed` (required) | 180 d |
| `hiring_announcement` | An explicit statement of hiring plans ("we're hiring 200 engineers in Lisbon"). Never inferred from boards, job counts or a careers page | - | 90 d |
| `expansion` | New office, market, region or legal entity | - | 180 d |
| `partnership` | A named partnership or integration announcement | - | 180 d |
| `product_launch` | Launch or general availability of a named product | - | 90 d |
| `layoff` | An announced reduction in force | - | 180 d |

`legal`/`regulatory` events (misattribution and defamation risk) and an
`other` bucket (noise) are deliberately not types. Adding a type is a
schema change plus a classifier change, not a config edit.

A signal can carry `counterparty` (the other party's name, as written in
the source, e.g. the acquired company or the partner) and `claim_subject`
(the span the claim is about, e.g. a person's name for a leadership change,
used only for the deduplication key). Neither is an identity: a
counterparty is not matched to any domain.

## 5. Company identity

A company is its normalized domain. For every item the identity check
answers three separate questions:

- **Publisher.** Is the item published on the company's own site? Only the
  first-party provider produces first-party items, and only for pages
  whose host is the site the company's discovery resolved to (root host or
  its `www.` form, as in the existing scope policy). `company_site` is
  recorded and the contract checks `site_key(publisher_host) ==
  company_site`. A third-party item whose host is the company's own site is
  rejected as inconsistent.
- **Mentioned entity.** Does the item name the company? Not sufficient on
  its own - customer stories, partner pages, competitor coverage and
  "companies like X" articles all mention a company without it being the
  subject of an event. Mention-only items are dropped and counted
  (`items_identity_not_established`).
- **Event participant.** Is the company a party to the event? Established
  in exactly two ways:
  - `first_person_statement` - a first-party item where the publisher
    speaks as the participant ("we raised", "we've acquired", "our Series
    B", "we're opening an office in"). Only allowed on first-party items.
    Being the publisher is not enough by itself: a VC firm's blog
    announcing a portfolio company's round, or a company blog post about
    industry news, has no first-person claim and produces nothing.
  - `named_subject` - one of the company's aliases is the grammatical
    subject (or, for `acquired`, the object) of the event phrase matched by
    the rule ("Acme raises", "Globex acquires Acme"). The matched alias is
    recorded.

Aliases come from the company's own site (`og:site_name`, JSON-LD
`Organization.name`) and the domain label. Stage 3 adds the rules that make
an alias usable: a minimum length, a common-word stoplist ("Notion",
"Linear", "Stripe" are fine names but also words), and matching on whole
words only. An alias that fails those rules can still support
`first_person_statement` on first-party items, never `named_subject` on
third-party ones.

Name-only third-party matches (the domain never appears) are dropped in
PR #7. A domain appearing in a URL or headline is evidence of a *mention*,
not of participation.

## 6. Sources

### First-party (primary)

The company's own news, press and blog pages and its RSS/Atom feeds, on its
root site only.

- **Finding sources, without re-fetching.** In order:
  1. The provider's own source registry (`signal_sources`, section 11): feed
     and index-page URLs found by an earlier signal run. A known source
     skips discovery entirely.
  2. A recent research run's persisted discovery for the same domain:
     `research_runs.discovery_result`, read-only, at most 7 days old, only
     with a matching `schema_version` (`from_dict` enforces it). Only
     `NEWS`/`PRESS`/`BLOG`/`HOME` pages are taken, and each URL is
     re-normalized and re-checked to be `ROOT_SITE` against the stored
     `root_url` before it is fetched. This reads stored data only; it
     imports nothing from the research services and does not change them.
  3. Otherwise, a reduced discovery of our own: `WebsiteDiscoveryService`
     with `SIGNAL_DISCOVERY_POLICY` (12 requests, 3 sitemaps, depth 1,
     20 s), called unchanged.
  4. Feed autodiscovery: `<link rel="alternate" type="application/rss+xml|
     application/atom+xml">` on the homepage and newsroom pages (new parser,
     Stage 3), on the same host only.
- **What is read.** Feed items (title, link, `pubDate`/`published`, summary)
  and article pages (`<title>`, JSON-LD `datePublished`,
  `article:published_time`, `<time datetime>`, body text). `dateModified`
  is never used as a publication date.
- **Coverage.** Good for funded startups and public companies with a
  newsroom; weak for small companies; self-promotional by nature (positive
  events over-represented, layoffs under-represented).
- **Cost.** $0 vendor spend. Bounded by budgets (section 13).

### First-party provider as built (Stage 3)

`app/services/first_party_signals.py` (fetching and orchestration) on top
of pure components in `app/signals/`: `feeds.py`, `article.py`, `dates.py`,
`aliases.py`, `classifier.py`. It returns a `SignalBatch` and never raises
for a collection failure.

- **Order (Stage 6).** The homepage first - pinned to the domain and its
  www variant, so a redirect to any other host is `redirect_rejected` and
  nothing else is fetched - then robots.txt for the host it landed on.
  Only then sources: the registry (healthy sources first, then those with
  3+ consecutive failures), then a stored research discovery, then the
  reduced discovery (which therefore never runs when robots.txt is
  unavailable or disallows the homepage; its root must be the same site).
  The homepage is read for `<link rel="alternate">` feeds and the company's
  names, and `NEWS`/`PRESS`/`BLOG` listing pages are read for article links. On a listing page, an article
  link must sit under the listing's path, have no query string, and not be
  pagination, tag or author pages. At most 4 source fetches.
- **Host pinning (Stage 6).** `allowed_hosts = {root host}` - the one host
  whose robots.txt was read - over https on every request and redirect
  hop; same-site URLs on the other www variant are fetched on the root host.
  Every redirect hop is also checked against robots.txt before it is
  requested (`SafeFetcher(allow_redirect=...)`). **An http-only site is
  refused** (`redirect_rejected`), because pinning requires https.
  Same-site `http://` links, feed links included, are fetched as https.
- **Items.** Feed entries newest first. An undated entry is upgraded to its
  article page (to find a date) while article fetches remain (12). Listing
  links are always fetched. Entries off the site count as
  `items_out_of_scope` and are never fetched. Items older than 365 days are
  skipped.
- **Revision identity.** sha256 of the extracted content (title, date,
  description, body text), not the raw bytes, so cache-busters and tokens
  don't create revisions.
- **Classification completeness.** Only an untruncated article page is
  `classification_complete`. A feed entry is an excerpt of an article, so a
  claim missing from it never invalidates anything.
- **Robots.** Every source and article URL is checked. Feed entries are used
  as the feed publishes them (the feed itself passed the robots check); only
  fetching an entry's page is subject to robots.txt.
- **Dates.** Feed `pubDate` / `published` / `dc:date`; on pages, JSON-LD
  `datePublished` on an article type, then `article:published_time`, then
  `<time>` (marked `datePublished`, or inside `<article>`). A date with no
  time zone is read as UTC. Implausible dates (before 1995, or more than a
  day after the observation) are dropped.
- **Classifier.** About 30 rules: 16 first-person and 15 named-subject (see
  section 5). First-person rules apply only to first-party items and never
  inside quotation marks. Text with hedges or hearsay before the match
  ("if", "would", "reportedly", "plans to") is refused. Funding needs an
  amount or a round, hiring needs a number, and products and counterparties
  need a capitalized name. "Cuts" without a staff object is not a layoff.
  Classifier v2 (Stage 6 audit) also refuses: hearsay *after* the match
  ("..., sources say"); first-person text attributed to someone else
  (", says Jane Doe") or spoken by a customer ("since switching to Acme,
  we..."); money raised *for* someone (charity); headcount as a modifier
  ("reduced staff turnover"); a feature of another product ("Kubernetes
  support"); "expanded to" (platforms - only "into" a market counts);
  title-case prepositions and titles taken for names ("Acquired By Globex",
  "Former Globex CEO"); and an acquisition object that is a possessive or a
  longer name ("Acme's analytics unit", "Acme Health"). `<blockquote>` and
  `<figure>` are boilerplate: testimonials are someone else's words.
  Event dates come only from the same sentence: "on March 3, 2026", "in
  March 2026", or "today"/"yesterday" relative to a real publication date.
  Rule ids are stored as `matched_rule`.
- **Aliases.** The domain label, `og:site_name`, and JSON-LD Organization
  and publisher names - from the homepage only (Stage 6: listing and
  article pages routinely carry partners', customers' and publishers'
  Organization markup) - with corporate suffixes stripped. A common word
  ("linear", "notion", "news", ...) is never usable for named-subject
  matches; first-person statements still work.
- **Source registry.** `signal_sources`, migration `0bc16e48914a`. It is
  written inside the fenced batch transaction (so a fenced-out worker
  cannot write it), and its fetch outcome and failure streak are
  order-safe. `load_sources` and `reusable_discovery` live in
  `app/db/signal_sources.py`. `reusable_discovery` returns None for a
  stale entry, another schema version, or a payload that doesn't parse.

### GDELT DOC 2.0 (experimental, disabled)

One `artlist` query per domain against `api.gdeltproject.org`.

- **Verified** (GDELT's announcement post): searches a rolling 3-month
  window; returns 75 records by default, up to 250 with `maxrecords`.
- **Not verified, so treated as unknown:** the rate limit (one secondhand
  source says one request per 5 seconds - we pace at one per 6 s
  globally), formal terms of use and attribution requirements, and how the
  query syntax handles short or common names.
- **Known operational limits:** `seendate` is when GDELT saw the article,
  not when it was published - it is stored as `provider_seen_at` and never
  used as a publication or event date. Titles may be machine-translated.
  Syndicated copies appear as separate records. Outages and empty
  responses happen and must not read as "no news".
- **What is kept:** only GDELT's own record (title, URL, source domain,
  seen date, language). The article itself is never fetched, so every
  GDELT signal is `third_party_report` + `provider_metadata_only`, and is
  not current by default (section 10).
- **Enabling it** needs: a validation script run by hand against a sample
  of domains (pacing, 429 behavior, empty-vs-error responses, identity
  precision on the sample), the result recorded under `docs/signals/`,
  and your approval. Same discipline as `scripts/validate_ats_provider.py`.

### GDELT provider as built (Stage 4)

`app/services/gdelt_signals.py` (fetch, pacing, records -> batch) and
`app/signals/gdelt.py` (pure query building and parsing). It is disabled:
nothing calls it, and enabling it requires every gate in section 15.

- **Index, not article.** A record (headline, URL, publisher domain,
  `seendate`, language) is all it has; no record URL is ever fetched. Every
  signal is `third_party_report` + `provider_metadata_only` + `unverified`,
  with `provider_title` evidence. Currency blocks it by default
  (`evidence_not_checked`). Its items are never `classification_complete`,
  because index metadata cannot show a claim is absent from an article.
- **Dates.** `seendate` becomes `provider_seen_at`. `published_at` is always
  null; GDELT gives no publication date. An event date exists only if the
  headline states one ("in March 2026"); "today" cannot apply without a
  publication date.
- **Identity.**
  - The query uses only names from the company's own site metadata, never
    the bare domain label. The orchestrator passes them from this run's
    first-party collection, or from the last identity stored on the
    first-party state row (section 18). A name must be a usable alias (not a common word, at
    least 3 characters) and quotable (letters, digits, spaces and `&.'-`, 4
    to 60 characters).
  - No such name means `failed / ambiguous_identity`, with no request and no
    gate slot.
  - A record becomes a claim only through a named-subject rule on its
    headline: the name must be the event's subject, or the acquired party.
    First-person rules never apply to a third party.
  - Mentions, other subjects ("Acme Robotics Bank raises..."), lowercase
    text, non-English records, and records hosted on the company's own site
    (first-party's job) produce nothing.
- **Retention.** Records that yield no claim are counted, not kept: no
  unrelated third-party headlines are stored.
- **Query.** `"<name>"` or `("<a>" OR "<b>")`, plus `sourcelang:english`;
  `mode=artlist&format=json&maxrecords=75&sort=datedesc`, with GDELT's
  default three-month window. No undocumented parameter is used.
- **Failures.**
  - An empty or non-JSON body, or a non-list `articles`, is
    `malformed_content`; it never reads as "no news". `{}` is a real empty
    result.
  - A text/HTML answer is `unsupported_content`.
  - Partly malformed records make the run partial.
  - Over 1 MiB is `response_too_large`.
  - 429 sets the shared cooldown and gives `rate_limited`.
  - 502/503/504 or a network error is retried once through the gate (two
    requests at most).
  - Other statuses map to their codes; a redirect is `redirect_rejected`.
  - A closed gate means `rate_limited` / `rate_gate_unavailable`, with no
    request made.
  - Budget exhaustion or the deadline gives its own code.
  - A bug gives `unexpected_error`.
- **Isolation.** It is a separate batch under its own `(domain, gdelt)`
  lease. A failed GDELT run records its attempt and changes nothing for
  first-party (tested).

### Deferred

SEC EDGAR Form D (US-only; needs a deliberate domain -> CIK design, since
filings carry issuer names and addresses but no website; requires a
declared User-Agent with a contact address; 10 requests/s), Google News RSS
(reportedly for non-commercial use), paid vendors. Hacker News was deferred
here as discussion, not events; its monthly hiring threads are now in
scope as their own source (section 19).

## 7. Deduplication

**Source identity** (`signal_source_items`): `(provider, source_key)`, where
`source_key = sha256("url:" + normalized_url)`. For first-party pages the
URL is the canonical URL when it is in scope, otherwise the final URL. A
feed item is keyed by its `link`, not its `guid` - GUIDs are often reused
or are not URLs - so a feed item and its article page are the same source
item. Two URLs on the same site with identical cleaned content are recorded
as aliases of one item.

**Signal identity** (`company_signals`): `(domain, signal_type, source_item,
claim_key)`, where `claim_key = sha256(signal_type | claim_role |
normalized claim_subject)[:32]`. One article can therefore carry several
claims (a CTO joining and a CFO leaving), and the same article redelivered
or re-read produces the same keys and no new rows.

**Not done:** merging different source items about the same event (a
TechCrunch article and the company's press release about one round). It
needs fuzzy matching on titles, amounts and dates, and a wrong merge (two
different rounds, two different acquisitions) is worse than a duplicate.
Consumers may see two signals for one event; each carries its own source,
so that is honest. Cross-source grouping can be added later as a separate,
reversible `signal_event_groups` association - never by merging rows.

## 8. Dates, robots and retention

### Dates

| Field | Meaning | Source |
|---|---|---|
| `event_date` (+ `precision`, `basis`, `evidence`) | When the event happened | Only from a dating phrase in the source |
| `published_at` (+ `source`) | When the source item was published | JSON-LD `datePublished`, `article:published_time`, feed `pubDate`/`published`, `<time datetime>` |
| `provider_seen_at` | When a third-party index saw it | GDELT `seendate` |
| `observed_at` | When we fetched or read it | Our clock, clamped to the DB clock |

`event_date.basis` is either:

- `explicit_in_text` - a date in the source text tied to the event ("closed
  on March 3, 2026", "in March 2026"); precision `day`, `month` or `year`.
- `relative_to_publication` - "today announced" / "yesterday" style phrases;
  the event date is derived from `published_at` **only because the phrase
  says so**, precision `day`, at most 2 days before publication (allowing
  for time zones). Requires a real `published_at`, never a provider-seen
  date.

Without either, `event_date` is null. A published date before 1995 or more
than a day after the observation is treated as unparseable (CMS default
dates are a real failure mode).

### Robots and source directives

- First-party fetches obey robots.txt for our user agent
  (`InroadSourcingBot`), using RFC 9309 semantics for signals: a 4xx
  robots.txt means no restrictions; a 5xx or network failure means
  **complete disallow** for that run (`robots_unavailable`). This is
  stricter than the crawler's allow-all fallback, on purpose.
- Feeds are not exempt from robots.txt.
- An article page whose `<meta name="robots">` carries `noindex`,
  `noarchive` or `nosnippet` is skipped entirely
  (`items_skipped_by_directive`).
- `X-Robots-Tag` is honored too (`app/signals/robots_directives.py`):
  untargeted values and values addressed to `InroadSourcingBot` apply;
  values for other crawlers do not. Header and meta directives combine as a
  union - the restriction wins whichever side states it. Skip directives
  apply to articles and to feeds (a feed that says `noarchive` contributes
  no entries); `nofollow` / `none` stops following a listing page's article
  links, the homepage's feed links, or a feed's entry pages.
- Third-party article URLs are never fetched, so no third-party robots.txt
  applies; GDELT's API is the only third-party host.

### What is stored, and for how long

Publicly reachable is not the same as free to copy and keep. So:

- Stored per source item: URL, publisher host, title (at most 300 chars),
  dates, a content hash per revision. **No article bodies**, unlike
  `source_documents` for crawled pages.
- Stored per signal: at most 2 evidence excerpts of at most 300 chars each
  - enough to show why the rule fired, not a reproduction.
- `signal_evidence.excerpt` is nullable: a retention or takedown job can
  purge the text while keeping its hash, the rule that matched, the source
  and the revision. The signal survives, marked as having purged evidence.
- **Needs a decision from you / legal before production enablement:**
  whether short excerpts and titles from first-party and third-party
  sources may be retained, for how long, and whether any attribution is
  owed. Nothing here is legal advice. Until then, collection stays off.
- The crawler's user agent points at `https://inroad.ai/bot`. Whether that
  page exists and says how to opt out is unverified - it should before any
  provider is enabled.

## 9. Revisions, corrections and invalidation

Every observation of a source item records a **revision** keyed by its
content hash (`signal_source_revisions`). Evidence rows reference the
revision they were checked against. Nothing is overwritten.

On re-observation of an item:

- **Same hash:** bump `last_observed_at` (only forward).
- **New hash, claim still present** (same claim key, evidence found in the
  new revision): new evidence rows for the new revision; old evidence
  stays, tied to its old revision; `event_date` follows the newest
  revision and the change is recorded.
- **New hash, claim no longer present:** the signal becomes
  `invalidated` with reason `claim_absent_from_revision`. A corrected
  article that changes the amount or the person produces a new claim key,
  so it shows up as one invalidated signal plus one new one - the
  correction is visible, not silent.
- **Source gone:** a 404 or 410 on the exact URL, observed at least twice,
  at least 24 h apart, after the last time the item was seen present.
  Then `invalidated` / `source_removed`. Timeouts, 5xx, 429, robots denials
  and budget exhaustion never count (same dual-absence idea as job
  closure in PR #6).
- **Robots now disallows the URL:** we cannot recheck it, so nothing
  changes.

Lifecycle rules (`app/domain/signal_lifecycle.py`):

- `active -> invalidated` on `claim_absent_from_revision`,
  `source_removed` or `manual_review`.
- `invalidated -> active` when the claim is observed again - **except**
  after `manual_review`, which no automatic event reverses or replaces;
  only `manual_reactivation` (a person) does.
- An event at or before the last transition (`observed_at <=
  lifecycle_changed_at`) changes nothing, so late or replayed observations
  cannot flip state back.
- An automatic invalidation must also be newer than the claim's last
  sighting (`last_observed_at`): an older revision that lacks the claim
  cannot outvote a newer one that has it, whatever the commit order.
- Every transition writes exactly one `signal_status_events` row, and so
  does creation (`from_status` NULL). Nothing is deleted.
- Claim absence only counts when the batch says the classifier covered the
  whole revision for that domain (`classification_complete`), with the same
  classifier version that produced the signal; and a revision that is
  already evidence for the claim is never also its absence.

Re-checking costs requests, so it is opportunistic: items still listed in
a feed are re-read for free; at most `max_item_fetches` article pages per
run, newest first.

## 10. Freshness and currency

Computed at read time by `assess_currency()` - never stored, so a signal
cannot go stale silently and no expiry job is needed.

Time-based `freshness`, given the type's window `W`, the read time `now`
and a one-day allowance for clock skew:

| Situation | `freshness` |
|---|---|
| `event_date` start after `now` + skew | `future_dated` |
| `event_date` start after the item's publication + skew (an announced plan) | `scheduled` |
| Earliest possible event date (`start`) within `W` | `current` |
| Latest possible event date (`end`) before the window | `stale` |
| Otherwise (a month or year straddles the window boundary) | `window_boundary_uncertain` |
| No `event_date`, publication before the window | `stale` (an event is reported on or after it happens) |
| No `event_date`, publication within the window | `recency_unconfirmed` |
| No `event_date`, no plausible publication date | `undated` |

`is_current` is true only if **all** hold: `freshness == current`,
lifecycle `active`, and the evidence was checked against content we
fetched - `excerpt_in_fetched_page` (an article page) or
`excerpt_in_fetched_feed` (a feed entry: the feed's summary, the article
itself unchecked; Stage 3 safety check). `provider_metadata_only` signals
(GDELT) are never current unless
the reader explicitly allows it. Every blocker is reported (`blockers`), and
the read endpoint always returns `claim_source`, `evidence_check` and
`independent_verification` next to the currency block, never folded into
one status.

This is conservative on purpose: many first-party posts will be
`recency_unconfirmed` because they never say when the event happened.
Stage 6 measures how many on a sample, so the trade-off is visible.

## 11. Persistence (Stage 2 - as built)

Migration `5c9ffcd6464b`, models in `app/models/`, persistence in
`app/db/signal_*.py`. All of it is additive and lives in the `sourcing`
schema.

### Ownership and isolation

- Nine new tables, one function (`sourcing.signal_history_guard()`) and
  its triggers. **No existing table is altered**: a test compares the full
  shape of every pre-existing table (columns, constraints, indexes,
  triggers) before upgrade, after upgrade and after downgrade.
- Every foreign key from a signal table points at another signal table.
  None points at `research_runs`, any PR #4-#6 table, or any other schema.
  No existing table references a signal table. Both are tested.
- Reusing a research run's stored discovery (section 6) is a read of
  `research_runs.discovery_result` in the first-party provider (Stage 3).
  It is not a foreign key, and no signal row records a research-run id.
- `alembic check` and a `compare_metadata` test pin models to migrations.

### Tables

| Table | Identity (UNIQUE) | Role |
|---|---|---|
| `signal_runs` | `request_id` | Collection request; run-claim fencing (`attempt`, `claim_expires_at`) |
| `signal_collection_states` | PK `(domain, provider)` | Lease + fencing token (`lease_epoch`) + last attempt; **the row every batch locks first** |
| `signal_provider_attempts` | `(signal_run_id, provider, lease_epoch)` | Append-only audit of each applied attempt; batch idempotency key |
| `signal_source_items` | `(provider, source_key)` | A source item; order-safe head only (first/last seen present, newest revision hash, `removed_at`) |
| `signal_source_revisions` | `(source_item_id, revision_hash)` | Immutable content of one observed version |
| `company_signals` | `(domain, signal_type, source_item_id, claim_key)` | One claim; order-safe head; lifecycle |
| `signal_evidence` | `(signal_id, revision_id, excerpt_sha256)` | Immutable excerpt, tied to the exact revision it was checked against |
| `signal_status_events` | `(signal_id, observed_at)` | Append-only lifecycle audit, creation included |
| `signal_source_absences` | `(source_item_id, attempt_id)` | Append-only 404/410 observations |

Every unique key also serves as the lookup index for its leading columns.
The only extra index is `company_signals (source_item_id, domain)`, which
claim-absence and removal processing query, and which also covers that
foreign key. The read endpoint's one index,
`company_signals_domain_read_idx (domain, first_observed_at DESC, id DESC)`,
came with it in Stage 5 (section 18). `signal_sources` (the first-party source registry) is
deferred to Stage 3, the first code that writes it.

**Database-enforced invariants (CHECKs):**
- `independent_verification = 'unverified'` only.
- `claim_source` matches `publisher_relation`.
- `first_person_statement` implies first-party.
- `named_subject` implies an alias.
- `not_established` is not storable.
- Role per type, from `ROLES_BY_TYPE`.
- Event-date fields are all set or all null.
- `invalidated` if and only if a reason is set.
- `published_at` comes with its source.
- Hash formats and text lengths match the domain constants.

### Revisions, evidence and lifecycle together

**One hash is one revision.** Revision content is immutable. Re-observing
a known hash only widens its `first`/`last_observed_at` window. If a parser
change derives a different title from the same content, the first
observation wins, so there are never two contradictory revisions of one
hash.

**Evidence is tied to its revision and its item.** Each row references
`(signal_id, source_item_id)` and `(revision_id, source_item_id)` through
composite foreign keys, so evidence cannot cite a revision of a different
article. `current_revision_id` on a signal is pinned to its own item the
same way. Re-reading the same revision adds nothing (`ON CONFLICT DO
NOTHING`). A newer revision that still makes the claim adds evidence rows
for that revision; the old ones stay.

**Signals have an order-safe head.** Descriptive columns follow the newest
observation of the claim (`CASE` on `last_observed_at`), first/last
observed use `LEAST`/`GREATEST`, and lifecycle columns change only through
`persist_transition`. That function compare-and-sets on the previous
`(status, changed_at)` and writes exactly one audit row.

**How lifecycle events are derived from a batch:**

| Event | Produced when |
|---|---|
| `claim_observed` | A claim is upserted. For a new signal this is the creation audit row; for an existing one it may reactivate it. |
| `claim_absent_from_revision` | The item is `classification_complete` for that domain, the classifier version matches, and the revision is not already evidence for the claim. |
| `source_removal_confirmed` | `removal_confirmed()` holds over this item's absences observed after its last sighting. |
| `manual_*` | `app/db/signal_lifecycle.invalidate_signal` / `reactivate_signal`. |

**Why replays can't create duplicates or contradictions:**
- The same `(run, provider, epoch)` is `ALREADY_APPLIED`.
- A new attempt with old observations adds history only.
- The lifecycle guards (`changed_at`, last sighting) refuse stale
  transitions.
- `UNIQUE (signal_id, observed_at)` backs up the rule that one instant
  produces at most one transition.

**History guards (triggers):**
- Deletes are refused on all seven history and head tables.
- Updates are refused except for a fixed list per table: observation
  windows, foreign-key `SET NULL` (so purging a run still works), and the
  evidence-text purge (`excerpt` to NULL with `excerpt_purged_at` set; the
  hash stays).
- Errors carry the table name only, never row data, and classify as
  `database_error` (SQLSTATE 55000).
- **No session-variable bypass.** The first draft had one
  (`sourcing.allow_history_purge`); custom session variables are settable
  by *any* role, so it was no boundary. A DML-only probe role was shown to
  enable it, and it was removed. The only ways around the guard are
  privileged: `SET session_replication_role = replica` (superuser, or an
  explicit `GRANT SET ON PARAMETER`), or the table owner disabling the
  trigger. Retention tooling and test cleanup use replica mode.
  `tests/test_signal_history_boundary.py` proves a DML-only role can do
  none of these.
- **Production-blocking (before collection is enabled):** today the app and
  Alembic share one `DATABASE_URL`, and locally that role is superuser and
  table owner. A process holding owner or superuser credentials can always
  disable a trigger, so the history guard is a real boundary only once the
  app runs as a separate DML-only role. Until then it guards against bugs,
  not against a compromised app credential. This is a deployment change -
  a migration/owner role and a runtime role - that the platform does not
  have yet (the same gap applies to every existing sourcing table).

### Leases and fencing

`signal_lease.py`. Acquiring a lease increments `lease_epoch` (the fencing
token) in one conditional `UPDATE`. That `UPDATE` succeeds only when the
lease is null, expired, or already this run's, and it runs on the database
clock. Under READ COMMITTED, concurrent acquirers queue on the row and
re-evaluate, so exactly one wins (tested with 8 at once).

Every batch starts with `lock_fenced_state`: `SELECT ... FOR UPDATE` on the
state row, then verify the run id, the epoch and liveness. Otherwise it
raises `LeaseLostError` (`superseded` / `expired` / `missing`) before
anything is written. That gives these guarantees:

- **Takeover during a batch.** A takeover needs the same row lock, so it
  lands strictly after an in-flight batch commits. The batch verified its
  lease under the lock, so its writes are linearized before the takeover.
  Tested by letting the lease expire while a batch holds the lock: the
  takeover is still waiting when the batch finishes.
- **Stale worker.** After a takeover, the old epoch no longer matches.
  Every later write is refused and nothing lands (tested).
- **Expired but not taken over.** Also refused. Holders must
  `renew_lease`; an expired lease is lost, never silently resumed.
- **Redelivered job.** Re-acquiring as the same run bumps the epoch too,
  which fences out an older incarnation of that very run.
- **Live lease.** A concurrent acquirer does not wait at all. The
  `UPDATE`'s condition fails on the live lease and it gets `lease=None`,
  which Stage 5 reports as `skipped / collection_in_progress`.

**Run claims** (`signal_run.py`) use the same pattern on `signal_runs`:
`claim_run` increments `attempt`, and can take over a `running` run only
after `claim_expires_at` has passed, and only while `attempt` is below the
job's `MAX_ATTEMPTS` (3). This is the recovery path that
research runs lack. `renew_claim`, `finish_run` and `fail_run` require
`(attempt, running, not expired)` in one `UPDATE`, and otherwise raise
`RunClaimLostError`.

### Transaction boundaries and partial failure

- **One transaction per `(run, provider)` batch.** `apply_signal_batch`
  never commits; the caller (`CompanySignalService._persist`) commits, or rolls back on
  any exception.
- **Within a batch, all or nothing.** Tests inject a failure at every step
  and get zero rows in every table, with the state row untouched.
- **Across providers, independent.** One provider failing to persist
  never touches another provider's data.
- **A failed provider** still persists a batch of its own: the attempt row
  and its state (`consecutive_failures + 1`, `last_failure_code`), with no
  observations. Usable and complete timestamps don't move.
- **A partial provider** persists what it read and moves `last_usable_at`,
  not `last_complete_at`. The recollection skip keys on `last_complete_at`,
  so a partial collection is retried.
- **Limits.** `bound_waits` applies the PR #6 `PersistencePolicy`
  (`SET LOCAL lock_timeout` 10 s, `statement_timeout` 30 s) first. A
  timeout raises and nothing is written. Errors reduce to
  `SignalPersistErrorCode` plus SQLSTATE via
  `classify_signal_persist_error`, which reuses `classify_persist_error`
  unchanged and maps lease loss to `lease_lost`. Tests confirm the limits
  don't outlive the transaction on a pooled connection, after either
  commit or rollback.
- **Three times, one order.**
  - `observed_at` is when the worker received the content. The batch
    carries it, and it is the only thing that orders observations. A late,
    retried or replayed delivery keeps its original `observed_at`, so it
    adds history but cannot become current.
  - Persistence times (`created_at`, `recorded_at`, `updated_at`,
    `last_attempt_at`) are audit only.
  - An item's current revision is the maximum of `(observed_at,
    revision_hash)`. That is a total order: exact time ties resolve
    identically in any commit order (the first draft let the first commit
    win). A signal's head follows the same order over the observations that
    made its claim.
  - Observations are clamped to the database clock read under the lock, so
    a worker clock running ahead cannot place an observation after a later
    manual action. A worker clock running *behind* cannot be detected;
    workers must be clock-synced.
  - Tested: an older observation persisted later never becomes current;
    ties resolve the same in both orders; replays cannot undo a manual
    reactivation; full history delivered in reverse converges to the same
    current state as forwards.
- **Lock order.** State row, then items in `source_key` order (present and
  gone together), each item's revision right after it, then signals in
  identity order with their evidence and lifecycle, then absence and
  removal targets in id order (locked `FOR UPDATE`), then the state
  update. Signals are keyed by provider-scoped items, so the state-row
  lock serializes everything for one pair. Only an item shared by two
  domains (an alias resolving to the same site) can be contended across
  pairs, and it is locked in the same order by both, so they cannot
  deadlock each other. A deadlock would still surface as `deadlock`.
- **Domain scoping.** Claim absence is scoped to the batch's domain:
  classifying a shared item for one domain never invalidates another
  domain's claim (tested).

## 12. Run outcomes

### Per provider

| `outcome` | Meaning | Requires |
|---|---|---|
| `disabled` | Flag off; nothing attempted | no requests, no failure code |
| `skipped` | Enabled, but not run: `recently_collected` or `collection_in_progress` | a skip reason, no requests |
| `no_sources` | Looked, and the company has no discoverable news sources | zero sources found |
| `succeeded` | Every source found was read within limits (it may have produced zero signals) | no failure code |
| `partial` | Some sources or items read, others failed or a limit was hit | the failure code that made it partial |
| `failed` | Nothing usable was read | a failure code; nothing persisted |

Persistence is reported separately: `not_attempted`, `persisted`, or
`persist_failed` with a `SignalPersistErrorCode` - the PR #6 database codes
one-to-one, plus `lease_lost` when a batch was fenced out
(`classify_signal_persist_error`). A provider is **usable** if it
`succeeded`, found `no_sources` or was `partial` and its data persisted, or
was skipped as `recently_collected` (fresh data exists from an earlier
run).

### Per run

| `collection_status` | When | Run `status` / `error_code` |
|---|---|---|
| `ok` | Every enabled provider usable and none partial | `completed` |
| `partial` | At least one usable, at least one not, or one partial | `completed` |
| `failed` | Nothing usable | `failed` / `collection_failed`, or `persistence_failed` if every enabled provider collected fine but failed to persist, or `collection_in_progress` if every enabled provider was skipped for a concurrent run |
| - | No provider enabled | `failed` / `no_providers_enabled` |

A run that found zero signals is `ok` only if the providers actually looked
(`succeeded`/`no_sources`); the summary always carries `sources_found`,
`sources_read`, `items_seen`, `requests_made` and the limits hit, so "we
looked and found nothing" is distinguishable from "we could not look".
**Absence of signals is never evidence that nothing happened.**

Other run-level codes, reused from the research-run lifecycle:
`dispatch_failed` (enqueue failed after the row was created),
`collection_disabled` (the flag was turned off between enqueue and
execution), `unexpected_error`.

### Failure codes (closed vocabulary, `SignalFailureCode`)

`unsafe_url`, `redirect_rejected`, `response_too_large`,
`unsupported_content`, `timeout`, `network_error`, `not_found`,
`rate_limited`, `provider_unavailable`, `unexpected_status`,
`rate_gate_unavailable`, `robots_disallowed`, `robots_unavailable`,
`malformed_content`, `budget_exhausted`, `deadline_exceeded`,
`item_limit_reached`, `persist_failed`, `ambiguous_identity` (no distinctive
company name to query a third-party index with), `unexpected_error`. Every
`DiscoveryFailureReason` maps to one of them (tested), and HTTP statuses
map deterministically (404/410 `not_found`, 429 `rate_limited`, 5xx
`provider_unavailable`, anything else `unexpected_status`).

## 13. Budgets and costs

Application policy in `app/domain/signal_policy.py`, not env config.

| Scope | Limit |
|---|---|
| Run (one company) | **40 requests - the ceiling for everything**, 75 s, 2 providers concurrently |
| Discovery fallback (only when no registry entry and no reusable discovery) | 12 requests, 3 sitemaps, depth 1, 20 s; **reserved from the first-party allowance** before it runs |
| First-party provider | 37 requests (12 fallback + 25 collection), 37 per host, 60 s; at most 4 sources, 50 items per source, 100 items, 12 article fetches; items older than 365 days skipped |
| GDELT provider | 2 requests, 20 s, 1 query, 75 records, never fetches articles; 90-day lookback (GDELT's own window) |
| Per response | 2 MiB compressed / 8 MiB decompressed, 3 redirects, 5 s connect / 10 s read |
| Persisted text | title 300, description 1,000, 2 excerpts x 300, counterparty 200, URL 2,048 chars |

`ScopedSignalBudget` charges the run, the provider and the host on every
request attempt, retries and redirect hops included, and enforces the run
and provider deadlines. A host key is the host without `www.`, matching the
scope policy's notion of the root site.

**Every request is inside the 40.** The earlier draft said "30 plus a
12-request discovery fallback = 42": the fallback ran on its own
`DiscoveryBudget`, outside the run budget. Corrected in Stage 2: before
calling `WebsiteDiscoveryService`, the first-party provider calls
`ScopedSignalBudget.reserve(12)` - all or nothing against the run, provider
and host limits - and afterwards `settle(stats.requests_made)` refunds what
discovery did not use. If discovery fails without reporting its count, the
reservation stays fully charged. `SignalCollectionPolicy` refuses a
fallback that would not fit inside the first-party allowance or deadline.

**Worst case per company:** 40 requests, every one counted.

**As built (Stage 3), with tests:**
- Every first-party request, including robots.txt, retries
  (502/503/504) and each redirect hop, goes through one
  `ScopedSignalBudget`. The provider-test site records every request that
  reaches the transport, and `budget.requests_made == len(site.hits) ==
  stats.requests_made` holds with two retries and a redirect in the mix.
- The discovery fallback is reserved up front and settled: with discovery
  reporting 5 requests, the total is exactly 5 plus the site's hits. A
  discovery failure keeps all 12 charged.
- Running out of budget mid-run ends fetching, not the provider. Dated feed
  entries that need no fetch are still observed, and the outcome is
  `partial` / `budget_exhausted`.
**Typical repeat run** (registry hit): robots.txt + 1-3 feeds + a few
article pages, about 5-8 requests. Vendor cost $0, LLM cost $0.
GDELT, when enabled: at one request per 6 s globally, at most about 14,000
queries a day across all workers - pacing, not money, is the limit.

## 14. Rate gate (Stage 4, as built)

`app/core/rate_gate.py`, `RedisRateGate`. Two keys per gated provider -
`sourcing:signals:rate:<provider>:next_free` and `...:cooldown_until`, both
milliseconds of Redis time - and one Lua script per operation, so reading,
deciding and writing is atomic for every worker. No scheduler, queue or
worker coordination beyond that.

**Reserve** (`RESERVE_SCRIPT`), exactly:
1. `now` = Redis `TIME` in ms. Worker clocks are never used.
2. If `now < cooldown_until`: deny (`rate_limited`), reporting the time
   left. State is unchanged.
3. `slot = max(now, next_free)`, `wait = slot - now`. A slot in the past
   banks no credit.
4. If `wait > max_wait`: deny (`rate_limited`); state is unchanged and
   nothing is reserved.
5. Otherwise set `next_free = slot + min_interval`, expiring 60 s after that
   slot, and return `wait`.
6. A key holding a non-number is corrupt state: the script errors, and the
   caller fails closed.

**Acquire** reserves, then sleeps `wait`. If `wait` is longer than the
caller's remaining deadline it refuses (`deadline_exceeded`) without
sending; the slot is spent.

**Cooldown** (`COOLDOWN_SCRIPT`) sets `cooldown_until = now + cooldown`
(GDELT: 15 min) and only ever extends: a shorter, later cooldown never
shortens a longer one.

**Guarantees and the tests that hold them (against real Redis):**
- **Pacing:** twelve workers on separate connections reserving at once get
  slots exactly one interval apart; the rest are denied, and nothing is
  granted twice.
- **Cooldown:** blocks every worker until it ends.
- **Fail closed:** an unreachable Redis, a slow Redis (2 s timeout), a
  script error, a malformed or unknown reply, or corrupt state gives
  `rate_gate_unavailable`, and nothing is sent.
- **Cancellation:** a cancelled waiter does not give its slot back. That
  slows the next caller rather than letting two through together.
- **Parity:** the script matches `decide_rate_gate()` (Stage 1's pure
  specification) across fresh, past-slot, inside-max-wait,
  exactly-max-wait, beyond-max-wait, cooling and cooled cases.

**No bypass:**
- `FetchPolicy` gained an optional `max_retries` (default 2, so existing
  callers are unchanged), and the GDELT fetch policy sets `max_retries=0`
  and `max_redirects=0`. `ProviderLimits` refuses a rate-gated provider
  whose fetch policy allows either.
- A GDELT retry (after 502/503/504 or a network error) is a new loop
  iteration: through the gate again, and charged to the budget again.
- A redirect is refused after one request; the hop is never made.
- Tested: two providers on separate Redis connections reach the API at
  least one interval apart by Redis time, and a 429 seen by one worker
  stops the other.

First-party sources are not globally gated (each company is its own host);
the per-host budget bounds them.

## 15. Gates: merging, controlled validation, production

Three different decisions, with three different bars. Each production
gate is a prerequisite, not a recommendation, and is recorded here with a
date and an owner when met; none is satisfied by code in this PR.

### 15.1 Merging the disabled code

Merging ships code that cannot collect. Required (all met by Stage 6,
`docs/signals/validation/REPORT.md` section 7):

- Every signal flag defaults to `false`, and a queued job re-checks them at
  run time (an old job collects nothing once collection is off).
- The suite, Ruff, format check and mypy are green; `alembic upgrade`,
  `downgrade` and `check` are clean and the migrations touch only signal
  tables in `sourcing`.
- No ATS setting or capability flag changes; no change to `inroad-api`,
  `inroad-web` or the research pipeline.
- The adversarial audit's verified in-scope defects are fixed or recorded
  here as accepted risks (section 16).

### 15.2 Controlled validation

Running a provider by hand against a small sample of real sites, outside
the service (`scripts/validate_signal_provider.py`) or in a non-production
environment with the flags on. Required:

- Manual, throttled (sequential, a pause per request, the 40-request run
  ceiling), never in CI, against public sites only.
- Page text stays outside the repository (`--review-out`); only aggregates
  and structural, hashed examples are committed.
- GDELT: no live request until its operational limits are confirmed from
  GDELT itself (not done - REPORT.md section 4). Offline validation only.
- A staging run with the flags on additionally needs gate 6 below (no
  public exposure of the endpoint) and its own database.

### 15.3 Production enablement

`SIGNAL_COLLECTION_ENABLED` and a provider flag may be turned on in
production only when **every** gate is met:

1. **Database role separation.** The application must connect as a
   dedicated runtime role with only `SELECT/INSERT/UPDATE/DELETE` on the
   `sourcing` schema - not superuser, not the table owner, without
   `CREATEROLE`, without `SET` on `session_replication_role`, and without
   `CREATE` on any schema (the guard functions pin their `search_path`, but
   a role that can create functions should not exist at runtime). No
   `TRUNCATE` grant. Migrations run as a separate owner role, from a
   separate credential. *Why:* the history guards are triggers, and an owner
   or superuser can disable them, so with today's single credential they
   guard against bugs, not against a compromised application. *Verify:* run
   `tests/test_signal_history_boundary.py`'s checks as the real runtime
   role (it must fail all three bypass routes) and record the result.
   *Scope:* a deployment and credential change (and `alembic/env.py`
   reading a separate URL). It is out of scope for PR #7 and is not done
   here; production credentials and roles are not touched.
2. **Retention and licensing sign-off** for titles, short excerpts, event-
   date phrases, descriptions and provider metadata (section 8), including
   any attribution requirement, and retention tooling that purges
   `description` and `event_date_evidence` along with excerpts (today only
   excerpts are purgeable). For GDELT, what has been reviewed is only
   GDELT's own about page (2026-10-21): it states that its datasets may be
   used without fee for academic, commercial or governmental purposes and
   that any use or redistribution must cite and link to the GDELT Project.
   It does not say whether that covers DOC API responses, and it cannot
   grant rights in the third-party headlines and URLs those responses
   carry. No legal review has been done; this gate needs one.
3. **Provider validation, with human review.** First-party: the Stage 6 run
   measured coverage and mechanics; its precision judgments are an
   AI-assisted first pass (29 candidates reviewed by Claude, not by a
   person) and **do not satisfy this gate**: a human reviewer must confirm
   or correct them over a larger sample (REPORT.md section 3). GDELT additionally: its operational
   limits confirmed from GDELT, then a small live probe measuring identity
   precision on real coverage, empty-vs-error responses (`{}` is assumed to
   mean "no results") and 429 behavior.
4. **Crawler identity page.** `https://inroad.ai/bot` exists and explains
   what the bot does and how to opt out (the User-Agent already points to
   it; today it does not exist).
5. **Redis for pacing.** Paced providers (GDELT) need the rate gate's Redis
   reachable from every worker; without it they fail closed by design.
6. **Access control on `/v1/company-signals`.** Today any caller that can
   reach the service can start runs: each accepted `POST` costs up to 40
   outbound requests to the domain it names, a new `request_id` always
   makes a new run (a domain whose collection keeps failing is never
   skipped as recently collected), and the jobs share the worker with
   research runs. Required: caller authentication (the platform's
   service-token work, A-03) **or** an ingress allow-list of the calling
   services plus a per-caller rate limit, and the service never reachable
   from the public internet. This PR deliberately adds no bespoke auth
   (CLAUDE.md, "Security boundary").
7. **Robots.txt honored by the discovery fallback (R1, unresolved).** The
   reduced discovery that first-party collection falls back to is the
   shared research code (`app/services/website_discovery.py`), which reads
   robots.txt only for `Sitemap:` declarations
   (`app/discovery/robots_parser.py` is not a crawl-policy engine) and
   fetches every declared sitemap with no Disallow check and no host pin.
   Observed live: elastic.co declares `/guide/sitemap.xml` and disallows
   `/guide/`; the fallback fetched it. No test covers this path. Required:
   the fallback honors Disallow and the site boundary for signal runs, or
   signals stop using it - either is a change outside PR #7's scope (it
   touches the research pipeline). The provider's own requests are
   robots-checked on every hop and had zero violations live.

## 16. Risks and open questions

- **Licensing and retention** of titles and excerpts needs a decision
  before production (section 8).
- **GDELT** terms, limits and identity precision are unverified; it stays
  off until validated.
- **Keyword rules** miss paraphrases and can misfire on headlines ("X
  acquired by Y" vs "X acquires Y"). Mitigated by participant rules,
  negative tests and recording `matched_rule`; measured in Stage 6.
- **Conservative currency** means many true, recent signals will show as
  `recency_unconfirmed`. Intended; measure before tuning.
- **First-party bias**: self-reported, positive-skewed coverage.
- **Reading `research_runs.discovery_result`** couples this pipeline to that
  column's serialization; guarded by `schema_version`, with fallback to our
  own discovery on any mismatch or parse failure.
- **Conditional GET** needs request headers in `SafeFetcher`; deferred.
- **Research runs can stay `running` forever** if a worker dies (existing
  behavior, not changed). Signal runs and leases expire and can be taken
  over for that reason, fenced by `attempt` / `lease_epoch`.
- **No consumer exists yet** (`inroad-intelligence` is empty); the read
  contract may need revision when one does.
- **Two copies of the transaction-limit helper.** `app/db/transaction_limits.py`
  duplicates `job_ingest.py`'s private `_bound_waits`, because ATS code is
  not modified in PR #7. Fold them together in a later cleanup.
- **Row-by-row writes.** A batch is at most 100 items and a few hundred
  statements, so `apply_signal_batch` writes one row per statement, which
  keeps the lock order obvious. Revisit only if batches grow.
- **Same-instant revisions.** Two different revisions observed at exactly
  the same clamped instant: the item head keeps whichever committed first.
  Both revisions and their evidence are stored either way.
- **GDELT identity is headline-deep.** A named-subject headline about a
  *different* company with the same distinctive name cannot be told apart
  from metadata alone. Mitigations: names only from the company's own
  site, the common-word stoplist, metadata-only provenance that is never
  current by default, and the enablement gate's precision measurement.
- **GDELT depends on first-party names.** With no site metadata (no
  `og:site_name`, no Organization JSON-LD) it is `ambiguous_identity` by
  design.
- **One Redis for pacing.** If it is down, GDELT stops (fail closed); the
  first-party provider is unaffected.
- **First-party coverage gaps (Stage 3).**
  - Newsrooms on a subdomain (`press.acme.com`, `blog.acme.com`) or a
    third-party host (Medium, Substack, a PR wire) are out of scope.
    Discovery scope is the root site only, the same as the crawler's.
  - JavaScript-rendered newsrooms show nothing without a browser, which is
    out of scope.
  - http-only sites are refused.
  - The classifier is English-only and pattern-based, so recall is
    deliberately low. Paraphrases, tables and image-only announcements
    are missed.
  - Aliases rely on the site's own metadata; a site without `og:site_name`
    or Organization JSON-LD has only its domain label.
- **Signal runs are bounded, not exactly-once.** A run is retried at most
  three times (claim expiry, then the 5-minute sweep re-enqueues it) and
  then failed as `run_abandoned`. A provider that collected but whose run
  was then taken over still has its own fenced, committed batch; the retry
  skips it as `recently_collected` and the summary says so
  (`data: reused_this_run`), distinct from another run's data
  (`reused_earlier_run`) and from a new collection (`collected`).
- **Keyset over a column that can move.** `first_observed_at` only moves
  earlier (a late-delivered older observation). A signal already served can
  then reappear on a later page - a duplicate, never a skip. Consumers
  deduplicate by `id`. (`current_only` pages are filtered in SQL with
  `CurrencyBounds`, so they are full until the last.)
- **No authentication** on `/v1/company-signals` - an enablement gate
  (section 15.3, gate 6), not an accepted production state.
- **Same-site variants and rebrands.** Every fetch is pinned to the one host
  whose robots.txt was read, so a site whose pages redirect between
  `acme.com` and `www.acme.com` loses those pages (`redirect_rejected`); a
  domain that redirects to another host is not collected at all (the
  caller requests the new domain). Correctness over coverage; measured in
  the validation report.
- **The discovery fallback does not honor robots.txt Disallow for
  sitemaps (R1) - unresolved, production gate 7.** It is shared, unchanged
  code with crawler semantics: it fetches every `Sitemap:` URL robots.txt
  declares, on any host and under any Disallow (seen live on elastic.co).
  It runs only after the signal provider has read robots.txt and found the
  homepage allowed, its requests are in the run budget and SSRF-checked,
  and nothing it finds off the site is used - which limits, but does not
  remove, the violation. Acceptable for merging disabled code only.
- **Event-date phrases and descriptions survive an excerpt purge**
  (retention tooling gap, gate 2).
- **Identity ties.** Two identities observed at the same instant keep
  whichever committed first.
- **Redundant removal filter.** Absences before the last sighting are
  excluded both in SQL and in `removal_confirmed()`; mutation testing shows
  either alone suffices. Kept as defense in depth.

## 17. Implementation checklist

Each stage leaves the suite, Ruff and mypy green and is reviewed before the
next starts. No stage commits, pushes or enables anything without approval.

**Stage 1 - domain contracts (this change)**
- [x] `app/domain/signals.py`: taxonomy, identity, claim source / evidence
  check / verification, dates, source items, evidence, candidates, keys,
  invariant errors, failure codes and mappings.
- [x] `app/domain/signal_policy.py`: fetch, provider and collection
  policies, discovery fallback and reuse policy, rate-gate policy and
  decision.
- [x] `app/domain/signal_freshness.py`: `assess_currency`.
- [x] `app/domain/signal_lifecycle.py`: lifecycle transitions, source
  removal confirmation.
- [x] `app/domain/signal_outcomes.py`: provider reports, collection verdict.
- [x] `SignalBudget` / `ScopedSignalBudget` in `app/domain/budget.py`.
- [x] Deterministic unit tests, plus a test that these modules import no
  network, database or Redis library.

**Stage 2 - persistence (built)**
- [x] Migration `5c9ffcd6464b` + models for section 11; history-guard
  triggers; `test_migration_schema.py` extended.
- [x] `app/db/signal_run.py`, `signal_lease.py`, `signal_ingest.py`,
  `signal_lifecycle.py`, `transaction_limits.py`.
- [x] Stage 1 corrections: request reservation (one 40-request ceiling),
  manual reactivation, last-sighting rule, `SignalPersistErrorCode`,
  `SignalBatch` contract.
- [x] Real-Postgres tests: migration round trip and isolation, dedup,
  revisions, evidence integrity, history guards, provenance CHECKs,
  lifecycle and audit, removal, fencing, run claims, concurrency,
  rollback on injected failures and timeouts, pooled-connection isolation.
- Read queries for the read endpoint move to Stage 5, with the endpoint
  (and only the indexes its queries need).

**Pre-Stage-3 persistence reviews (done)**
- [x] Removed the session-variable purge bypass (any role could set it);
  privilege-boundary tests with a DML-only role; production role
  separation recorded as blocking for enablement (section 11).
- [x] Total revision order `(observed_at, revision_hash)`; replay and
  late-delivery tests (section 11).

**Stage 3 safety checks (done)**
- [x] Evidence provenance is exact: `excerpt_in_fetched_page` vs
  `excerpt_in_fetched_feed` vs `provider_metadata_only`; evidence kinds per
  source kind enforced by the contract; a borrowed feed title is never
  classified as page content (that bug was found and fixed).
- [x] `X-Robots-Tag` exposed by `SafeFetcher` and honored (section 8).
- [x] Historical URLs revalidated: the current site is established by
  fetching the domain's homepage now; only registry rows and stored pages
  on that site are used, each scope/robots/SSRF-checked at fetch time.
- [x] Database-role separation documented as a mandatory enablement gate
  (section 15).

**Stage 3 - first-party provider (built)**
- [x] `signal_sources` registry (migration `0bc16e48914a`), fenced writes,
  order-safe streaks; stored-discovery reuse.
- [x] Feed autodiscovery, RSS/Atom/RDF parsing (defusedxml), article date,
  robots-meta and body extraction, aliases, deterministic classifier with
  negative cases.
- [x] Provider: source order, RFC 9309 robots, host pinning, budget
  accounting, outcomes, failure codes - mock-site tests for each; real
  Postgres integration tests.
- The planned generic adapter base is not built: with one fetching provider
  it would be speculative. It can be extracted when GDELT (Stage 4) gives
  it a second implementation.

**Stage 4 - GDELT and the rate gate (built, disabled)**
- [x] Lua rate gate (section 14), real-Redis tests incl. concurrency,
  cooldown, fail-closed, cancellation, parity with `decide_rate_gate`.
- [x] Optional `FetchPolicy.max_retries`; gated providers refuse hidden
  retries/redirects.
- [x] GDELT provider (section 6): identity, metadata-only provenance,
  failure modes, pacing; persistence compatibility on real Postgres.
- [x] A drift guard comparing every enum-backed CHECK constraint in the
  database with the Python enums (autogenerate does not compare CHECKs).
- Mutation testing note: a mutant and its original can have the same size
  and the same mtime second, and Python then reuses stale bytecode - which
  can report a mutant as killed or surviving falsely. Stage 4 found this
  (stale mutant bytecode failed three tests after a clean restore); the
  harness now deletes `__pycache__` and runs with
  `PYTHONDONTWRITEBYTECODE=1`, and the Stage 2-4 suites were re-run that
  way. The clean re-run exposed two weak GDELT tests (strengthened) and
  three equivalent mutants, kept as defense in depth: the SQL pre-filter on
  absences before the last sighting, the failed-batch observation guard,
  and the registry's stored `site` column check (the authoritative check
  is each URL against the *current* site, made at fetch time).

**Stage 5 - orchestration, job, API (built, disabled)**
- [x] Pre-checks: the gate slot is awaited before any GDELT request;
  cancellation, an expired deadline or a failed gate sends nothing; every
  attempt is charged; the existing `SafeFetcher` policies keep their
  retries (`tests/test_gdelt_gate_timing.py`). One defect found and fixed:
  first-party names never reached GDELT - now `CompanyIdentity`, carried
  on the first-party batch and stored on its state row.
- [x] Migration `31019868ef26`: identity columns on
  `signal_collection_states`, the read index, `run_abandoned`.
- [x] Settings flags (all `false`), `CompanySignalService` (provider
  isolation, own transaction per provider, heartbeat-renewed leases),
  `collect_company_signals` job with claim heartbeat, timeout and attempt
  limit, `recover_signal_runs` cron sweep.
- [x] `POST /v1/company-signals`, `GET /v1/company-signals/runs/{id}`,
  `GET /v1/company-signals?domain=` (keyset pages, currency at read time,
  coverage, invalidated hidden by default).
- [x] Real Postgres + Redis tests for every row of section 12, lease
  takeover, crash recovery, cancellation, timeouts, duplicate delivery,
  idempotency and pagination; targeted mutation tests.

**Stage 6 - validation, audit, docs**
- [x] Stage 5 risks: `current_only` filtered in SQL (`CurrencyBounds`, held
  in parity with `assess_currency` by a test); reused vs collected data in
  the run summary (schema v2); access control made production gate 6.
- [x] `scripts/validate_signal_provider.py` (live first-party, throttled,
  manual) and `scripts/validate_gdelt_offline.py` (no GDELT request);
  report and aggregate evidence in `docs/signals/validation/`.
- [x] Adversarial audit of the whole PR (network, persistence, concurrency,
  API/provenance); fixes and accepted risks in REPORT.md section 5.
- [x] Migration `0e7063f774f7`: head-table identity guards, widen-only
  observation windows, set-once purge time, TRUNCATE guards, fixed
  `search_path`, recovery-sweep indexes.
- [x] Classifier v2 (attribution, hearsay, charity, feature, title-case).
- [ ] Human review of the precision sample (gate 3) - not done.
- [ ] GDELT live probe - deferred until its limits are confirmed.

## 18. Orchestration, worker and API (Stage 5, as built)

### Flags

| Setting | Default | Effect when `false` |
|---|---|---|
| `SIGNAL_COLLECTION_ENABLED` | `false` | `POST` is `503 signal_collection_disabled`; a queued job fails its run as `collection_disabled` before fetching anything |
| `SIGNAL_PROVIDER_FIRST_PARTY_ENABLED` | `false` | first-party is `disabled` in the run summary |
| `SIGNAL_PROVIDER_GDELT_ENABLED` | `false` | GDELT is `disabled`; no rate gate is built |

With collection on but no provider on, `POST` is
`503 no_signal_providers_enabled` and a queued run fails as
`no_providers_enabled`. The API check is a courtesy; the job re-reads the
flags when it runs, which is what makes an old queued job harmless. ATS
settings and capability flags are untouched.

### Orchestration (`app/services/company_signals.py`)

`CompanySignalService.collect(claim)` builds one `SignalBudget` for the run
and runs first-party, then GDELT. For each enabled provider:

1. Acquire the fenced `(domain, provider)` lease. A live lease elsewhere is
   `skipped / collection_in_progress`. A `last_complete_at` inside the
   provider's recollection interval is `skipped / recently_collected`, and
   the lease is released at once.
2. Collect while a heartbeat renews the lease every third of its duration.
   Losing it stops renewal; the write is then refused whole by the fence.
   An exception from a provider becomes a `failed / unexpected_error` batch;
   cancellation propagates.
3. Persist in its own session and transaction (`apply_signal_batch`,
   releasing the lease). A persistence error is classified
   (`classify_signal_persist_error`), logged by code only, and the lease is
   released. A GDELT failure therefore cannot roll back a committed
   first-party batch.

GDELT needs a `CompanyIdentity` (site, names, observed at): the one this
run's first-party batch carries, else the one stored on the first-party
state row (written order-safely: an older observation never overwrites a
newer one). None means `skipped / identity_unavailable`, with no request.
GDELT enabled without a rate gate is `failed / rate_gate_unavailable`.

A failed collection never invalidates or ages anything: a failed batch has
no observations, so it records the attempt only.

### Worker (`app/jobs/collect_company_signals.py`)

- `collect_company_signals(run_id)`: claim (`CLAIM_TTL` 10 min, at most
  `MAX_ATTEMPTS` 3) -> flag check -> the service, under a heartbeat that
  renews the claim and cancels the work if the claim is lost ->
  `finish_run` with the verdict and summary, conditional on the claim.
  `RUN_TIMEOUT_SECONDS` (180) bounds the run; on timeout the work is
  cancelled and the run fails `unexpected_error`. Any other exception fails
  the run with the same generic code and is logged without its text.
- Duplicate or late deliveries no-op at the claim. A worker that lost its
  claim writes nothing more to the run, and its provider writes are
  separately fenced.
- `recover_signal_runs`, a cron every 5 minutes: running runs with an
  expired claim and no attempts left fail as `run_abandoned`; pending runs
  older than 15 minutes and expired running runs are re-enqueued with job
  id `signal-recover:{run_id}:{attempt}` (at most 100 per sweep).
- Logs carry run ids, providers, outcomes, codes, counts and durations -
  never URLs, excerpts, provider payloads or exception text.

### API (`app/api/company_signals.py`)

- `POST /v1/company-signals` `{domain, request_id}` -> `202` with the run.
  Same `request_id` and domain returns the existing run without
  re-enqueueing; a different domain is `409 request_id_conflict`; a bad
  domain is `422 invalid_domain`; an enqueue failure marks the run
  `failed / dispatch_failed`. The job id is `signal-run:{run_id}`.
- `GET /v1/company-signals/runs/{id}` -> status, `collection_status`,
  attempt, timestamps, a generic error, and the summary (per-provider
  outcome, skip reason, failure code, persistence, duration, stats, and
  the run's `requests_made`). `404 signal_run_not_found`.
- `GET /v1/company-signals?domain=&limit=&cursor=&include_invalidated=&current_only=`
  -> `coverage` (each provider's last attempt, so "no signals" is
  distinguishable from "could not look") and `signals`, newest observed
  first by keyset `(first_observed_at, id)`. `limit` is 1-100 (default 20);
  the cursor is opaque. Each signal separates `provenance` (claim source,
  evidence check, `independent_verification: "unverified"` - the schema
  cannot express anything else), `dates` (event date with its evidence
  phrase, published-at with its source, provider-seen, first/last
  observed), evidence from the current revision only (excerpts `null` once
  purged), lifecycle, and `currency` computed at read time. Invalidated
  signals are excluded unless `include_invalidated=true`; their history is
  kept either way.

## 19. Hacker News hiring posts

Status: **slices 1-9 built - the parser (`app/signals/hn.py`, offline
`scripts/measure_hn_parser.py`), the reader (`app/services/hn_client.py`,
live `scripts/probe_hn_intake.py`), the vocabulary and tables for mentions
and identity resolutions (migration `370d96a80107`), the matcher
(`app/services/identity_matcher.py`, live `scripts/probe_hn_matching.py`),
the recorder (`app/services/hn_ingest.py`, migration `5ec3c245aa50`) and
the intake job (`app/jobs/hn_intake.py`, `app/services/hn_intake.py`,
migration `0f1927bd7c61`), retiring signals, and the read side (dated by
the thread's month, HN coverage; migration `e813c966de57`); validated end to
end on a disposable database.** The job is off: `HN_INTAKE_ENABLED`
defaults to `false`, and production still needs the section 15 gates
(retention, the bot page, the runtime role). Paid sources are out of scope; this is the first
of the free third-party sources.

### Why this source

The monthly "Ask HN: Who is hiring?" thread is companies, usually a founder
or an engineer, stating that they are hiring, in a mostly regular header
(`Company | Role | Location | ...`). Measured on the July-September 2026
threads: 227-258 top-level posts each, 84-91% with a `|` header, 86-87%
with at least one link.

Access is the official API (`hacker-news.firebaseio.com/v0`): no key, and
its README says "There is currently no rate limit". No usage terms are
published, so we keep to short excerpts and structured fields (section 8)
and pace requests ourselves. Algolia's HN search is a third-party copy: it
can lag, and a post missing from it is not proof of deletion. It is used
only for offline measurement, never by the product.

Free sources considered and not used: Reddit (its free Data API tier is
non-commercial), LinkedIn and X (no free legitimate access to posts), Google
News RSS (reportedly non-commercial). Press-wire feeds and Bluesky wait on a
terms check. SEC EDGAR Form D is the next source and gets its own section.

### Rules

- **Only the hiring thread.** A thread counts only if `whoishiring` posted
  it as a story titled exactly `Ask HN: Who is hiring? (<Month> <YYYY>)`.
  "Who wants to be hired?" is people describing themselves; it is never
  read.
- **Only posts.** A post is a live top-level comment of that thread.
  Replies, deleted and dead items are not posts.
- **No author.** The poster's username is never kept; the parser's output
  has no field for it.
- **A post is the poster's claim.** It is not the company's own statement
  and not a press report, so it will carry its own `claim_source`
  (`self_posted_third_party_site`, a later slice). Nothing is "verified".
- **No signal without a match.** A post names a company; it never proves
  which domain that company owns. The parser does not guess. A signal is
  created only once a mention is matched to a domain with recorded proof
  (a later slice); a post that cannot be matched stays unmatched.
- **Links are data.** The parser never fetches a link. Each link is kept
  normalized, with its host, and with the ATS board it points at when
  `app/ats/detector.py` recognizes one. Links back to HN are dropped.
- **Malformed is not empty.** A body that is not a JSON object with an id
  is `HnParseError`; the API's `null` means an unknown id.

### Parser output (`HnPost`)

`item_id`, `thread_id`, `posted_at` (the item's time), `status`
(`parsed` | `no_header` | `no_company`), `header` (the first line as plain
text, at most 300 characters - the future evidence excerpt), `company_name`
(the first header field without URLs or trailing parenthetical notes such
as "(YC W24)"), `header_fields` (the other fields as written), `links`.
Role, location and remote are not classified: no consumer needs them yet,
and the raw fields keep that possible later. When a header has no `|`, an
em or en dash with spaces around it separates fields instead; a plain
hyphen never does. A first field that reads as a role, a work mode, a
location list (a comma) or a sentence about hiring is `no_company`, not a
name.

Measured on the September 2026 thread through the official API
(`docs/signals/validation/evidence/hn-parser-2026-09.json`, counts only; the
evidence files cited in this document are generated locally and not committed):
248 live posts, 227 `parsed` (91.5%), 8 `no_company`, 13 `no_header`;
86.7% of posts carry a link and 16.5% a recognized ATS board. Reviewing all
227 names by hand found one wrong ("NYC", a location in the company slot).
A plain-hyphen separator was tried and dropped: on this thread it added one
right company and one wrong one. The parser is not the safety boundary for
a wrong name - matching is: no company site is named "NYC".

### Reader (`HnClient`)

- `latest_hiring_thread` reads `user/whoishiring` and checks its newest
  submissions in API order, at most `max_thread_candidates` (6: the user
  posts three stories a month), stopping at the first live hiring thread.
- `thread` re-reads a known thread for its current post ids.
- `posts` reads the ids the caller passes - new ids on a poll, every id on
  the final pass - at most `max_posts_per_run` (350), `concurrency` (4) at
  a time, and sorts them into posts, removed (deleted, dead, or `null`) and
  skipped (malformed, a reply, or an answer for another id). The first
  failure that would repeat (budget, deadline, 429, 5xx after retries,
  network) stops new requests; what was read is kept and the rest is
  `unfetched` with `stopped_by`, so the next poll picks it up.
- Every request goes through `SafeFetcher`: `allowed_hosts` is the API host
  only, no redirects, JSON only, 256 KiB per response, and charged to a
  `FeedBudget` (`HnIntakePolicy`: 450 requests, 300 s). Failures use the
  signal vocabulary (`SignalFailureCode`).

Live probes (`docs/signals/validation/evidence/hn-intake-probe-*.json`,
counts only): the September 2026 thread read in 301 requests and 30 s with
the same counts as the offline measurement; the latest thread (October
2026) was found in 2 requests and read in 321 requests and 30 s, 235 of
266 live posts parsed.

### Schedule

Measured on the same three threads: 58-72% of posts arrive on day 1,
75-89% by day 3, 89-94% by day 7 and all of them by day 14, after which the
thread takes no new comments. So: every 3 hours on days 0-2, daily on days
3-14, one final pass on day 14 that also re-checks every post for deletion,
then stop. Later polls fetch only ids not seen before. About 500-700
requests a month to HN, plus about two per new post to company sites.

As built (`app/domain/hn_schedule.py`, limits in `HnIntakePolicy`):
`next_poll` answers from the thread's stored `posted_at` and the database
clock. A thread never polled is polled at once; after that a poll is due
3 hours (days 0-2) or a day (days 3-14) after the last one *started*, less
15 minutes, so a slow run does not push the next one a whole interval. From
day 14 the answer is the final pass until it succeeds; a closed thread is
never polled again.

### Intake job (`intake_hn_hiring`)

An arq cron at minute 17 of every third hour (00:17, 03:17, ... UTC; the
thread appears about 15:00 UTC on the first weekday of the month). It does
nothing unless `HN_INTAKE_ENABLED` is true, checked on every run. One run
at a time: the cron has a fixed job id, so arq will not enqueue it while one
is queued or running, and its timeout (15 minutes) is far below the
interval. Every write is safe to repeat, so a run started by hand alongside
it only repeats work.

One run (`HnIntake.run`):

1. The open thread is the newest row of `hn_hiring_threads` with no
   `final_pass_at`. With none, the latest "Who is hiring?" thread is looked
   up (2 requests) and adopted when new; one already closed is left alone.
2. `next_poll` decides; nothing due means the run ends there, with no
   request at all.
3. `start_poll` records the poll's kind and start before any work.
4. The thread is re-read for its post ids. A poll of new posts reads the
   ids not in `seen_item_ids`; the final pass reads every id and retries
   ambiguous decisions. Posts are recorded four at a time
   (`HnPostRecorder`), matching under its own budget (1000 requests, 480 s).
5. `finish_poll` stores the outcome and adds to `seen_item_ids` only the ids
   fully handled: posts recorded, plus deleted and malformed items. A post
   that failed or was not reached is read again next time. The final pass
   closes the thread only if it succeeded.

The first failure that would repeat - budget, deadline, rate limit, 5xx,
network, the database - stops new work and makes the poll `partial` with
that code. A missing thread, or a failed lookup, is `failed`. Nothing is
lost, only deferred. `hn_hiring_threads` is progress, not history: it is
updated in place, with CHECKs on the poll kind, outcome and failure code.

Tested against Postgres with the fake API and a scripted matcher
(`tests/test_hn_intake.py`): adoption, a run before the next poll is due
making no request, a later poll reading only the new post, the final pass
re-reading everything, retrying only the ambiguous decision and closing
the thread, budget exhaustion leaving the rest for the next run, a final
pass that does not finish leaving the thread open, and failures.

### Currency

A hiring post is dated by the month its thread names - event date
basis `thread_month` (migration `e813c966de57`): month precision, the
month's first day, and the thread's title ("Ask HN: Who is hiring?
(October 2026)") as the evidence. The post never states a date itself, but
it answers a thread that does; a post cannot predate its thread's month
(a contract check). `FreshnessPolicy.basis_windows` gives `thread_month`
its own 45-day window in place of the 90-day `hiring_announcement` one, so
an October post is current until about November 15, when the next thread
closes; a company that posts again is current again. The SQL filter
(`signal_reads._is_current`, from `CurrencyBounds.basis_window_starts`)
applies the same window, and the parity test now compares the query's own
result as well, since the service re-checks every row in Python and would
otherwise hide a filter that lets too much through.

### Vocabulary and identity tables (`370d96a80107`)

New values, each in its Python enum and its database CHECK (the migration
test compares the two):

| Enum | Value | Meaning |
|---|---|---|
| `SignalProvider` | `hn_hiring` | HN hiring posts. Not a company-run provider: `COMPANY_RUN_PROVIDERS` (first-party, GDELT) is what `SignalCollectionPolicy` holds limits for, and limits for any other provider are refused |
| `SourceKind` | `community_post` | A post on a site the company does not own, read whole from that site's API; counts as fetched. Its evidence is `body_text` only |
| `ClaimSource` | `self_posted_third_party_site` | Someone presenting themselves as the company posted it there. Third-party providers map to their claim source in `THIRD_PARTY_CLAIM_SOURCES` |
| `EvidenceCheck` | `excerpt_in_fetched_post` | The excerpt was found in the post we read |

An HN signal is `publisher_relation = third_party` and `participant_basis =
named_subject` with the post's company name as `matched_alias`; the
existing provenance CHECKs hold unchanged.

Two history tables (`app/domain/signal_identity.py`,
`app/db/signal_identity.py`):

- `signal_mentions`: what one revision names - `kind` (`company`),
  `mention_key` (sha256 of kind and the name lowercased with spacing
  collapsed, 32 hex), `name` (at most 200), `links` (at most 10, each
  `url`, `host` and an optional ATS `board_provider`/`board_token`). Unique
  per `(revision_id, kind, mention_key)`; a composite FK pins the revision
  to the mention's own source item. A replay returns the existing row.
- `signal_identity_resolutions`: one decision per row - `status`
  (`resolved` | `ambiguous` | `rejected`), `method`
  (`item_link_site_name`), the candidate `domain`, `proof` (at most 6
  steps of `item_link` | `site_url` | `site_name`), `resolver_version`,
  `decided_at`. `resolved` needs a domain and at least one proof step (a
  CHECK as well as the domain type). The newest decision per mention is
  current; one per `(mention_id, decided_at)`, so a replay adds nothing and
  the first write stands.

Both refuse UPDATE, DELETE and TRUNCATE through the existing guards. Their
FKs are RESTRICT and stay inside the signal tables. The same migration fixes
`signal_history_guard()` for tables with no allowed changes: it looped over
a NULL `TG_ARGV` and raised 22004 instead of 55000 (`signal_source_absences`
had the same path; the update was refused either way).

An `hn_hiring` signal exists only for a domain its post's resolution
resolved to: the only code that builds one, `hn_claims.hiring_claim`,
refuses any other decision, and the recorder writes the decision and the
signal in one transaction. Retiring is below.

### Matching a mention to a domain (`item_link_site_name`)

Pure rules in `app/signals/identity_match.py`; fetching in
`SiteNameMatcher` (`app/services/identity_matcher.py`, resolver version
`site-name-v1`).

1. **Candidates.** The mention's links in post order, as registrable
   domains (`careers.acme.co.uk` is `acme.co.uk`), distinct, at most
   `IdentityMatchPolicy.max_candidates` (2). ATS board links, non-public
   hosts (`research_target`) and `PLATFORM_DOMAINS` (profiles, repos, forms,
   job systems, link shorteners) are skipped: their homepage is never one
   company's. The filter only saves requests; the name check below is what
   keeps a wrong site out.
2. **robots.txt first**, RFC 9309: 4xx is no rules; 5xx, 429 or no answer
   means the site cannot be read now. The homepage must be allowed.
3. **The homepage**, `https://<domain>/`, pinned to the domain and its
   `www.` variant; every redirect hop is checked against robots.txt, and a
   redirect to any other host is refused, not followed.
4. **The name.** The site's own names (`og:site_name`, JSON-LD
   Organization) are compared with the mention, ignoring case, spacing,
   punctuation, legal suffixes ("Inc.", "GmbH") and a domain-like name's TLD
   ("Modash.io" is "Modash"). A name that shares the other's leading words
   also matches when that part is at least 4 characters and the domain's
   label contains its first word ("Odin" on `useodin.com` is "ODIN Labs,
   Inc."). Only when the site declares no name is the homepage title used,
   and then only a title segment equal to the mention counts (`site_title`
   proof, weaker than `site_name`); a title that does not match decides
   nothing. Body text is never read.

| Outcome | Status | Proof |
|---|---|---|
| A site name or title segment matches | `resolved` | item link, site URL, `site_name` or `site_title` |
| The site names someone else | `rejected` | item link, site URL, the site's first name |
| No usable link | `rejected` (no domain) | none |
| robots.txt refuses or is unavailable, the site cannot be reached, it names itself nowhere, or it fails unexpectedly | `ambiguous` | what was read |

Candidates are tried in order and the first `resolved` wins; otherwise an
`ambiguous` one is preferred over a `rejected` one, since it can still
change. Running out of budget or time raises `MatchStopped` and decides
nothing.

Measured live on the September 2026 thread
(`docs/signals/validation/evidence/hn-matching-2026-09.json`, counts only;
469 requests to company sites, 86 s): of 227 posts naming a company, 135
`resolved` (92 by site name, 43 by title), 69 `rejected` (62 without a
usable link, 7 naming someone else) and 23 `ambiguous` (10 without a
name, 7 unreachable, 6 refused by robots.txt). Every one of the 135 was
checked by hand against the post and the site: none was wrong. The first
pass, site names only and exact, resolved 83; the 52 added by leading-word
and title matching were each checked the same way.

### Recording a post (`HnPostRecorder`)

`app/signals/hn_claims.py` turns a parsed post into the signal model, pure:

- **Source item.** `hn_hiring` / `community_post`, URL
  `https://news.ycombinator.com/item?id=<id>` (also the normalized URL, so
  the source key is stable), titled by the header, revision hash = sha256
  of the post's text (an edit is a new revision), `published_at` = the
  item's `time` with source `provider_item_time` (migration
  `5ec3c245aa50`: the site's own API says when it was posted). A post whose
  first line has no text is not stored.
- **Mention.** The header's company and the post's links (ATS boards
  marked).
- **Claim**, for a resolved decision only: `hiring_announcement` about the
  resolved domain, `third_party` / `named_subject` with the post's company
  as `matched_alias`, `company_site` = the domain, evidence = the header as
  `body_text` (rule `hn.hiring_thread.post_header`), no event date.

`HnPostRecorder.record(post, budget, retry_ambiguous=False)`:

1. One transaction (with the PR #6 lock and statement timeouts): the
   database clock, the source item and revision (`observe_source`, shared
   with company runs, with no provider attempt), the mention, and the
   mention's current decision. Committed.
2. No transaction: if there is no decision yet - or the caller asks and
   the current one is `ambiguous` - the matcher decides. `MatchStopped`
   propagates and leaves the post stored and undecided.
3. One transaction: a new decision is stored, and for a resolved one the
   claim (`observe_claim`, shared with company runs, with no attempt and no
   run). Committed.

Reading a post again re-observes its revision and its signal (windows
widen, nothing is duplicated) without asking the matcher. Tested against
Postgres with a stand-in matcher (`tests/test_hn_ingest.py`); the matcher
itself was measured live in slice 4.

Currency: with no event date, the read side computes `recency_unconfirmed`
for these signals, so none is `current` yet. The window in "Currency
(planned)" above needs a deliberate rule (the post is the statement, so its
publication dates it) and lands with the read path.

### Retiring signals

With the lifecycle events company runs use (`signal_ingest.apply_removal`,
`apply_claim_absence`, now shared), never a delete:

- **A deleted post.** HN marks it `deleted` or `dead` (or answers `null`):
  the site's own word, so one observation is enough - unlike a web page,
  which needs spaced 404s. `HnPostRecorder.remove` sets the item's
  `removed_at` (`signal_ingest.remove_source`) and invalidates its signals
  as `source_removed`. Polls of new posts never re-read a post, so
  deletions are found by the final pass.
- **An edit that no longer makes the claim.** An edit is a new revision,
  decided anew. When that decision is final - resolved to another domain,
  rejected, or the revision names no company - the post's claims that the
  revision does not make are invalidated as `claim_absent_from_revision`.
  A claim the new revision makes again (same domain) is re-observed, not
  retired. An `ambiguous` decision proves nothing and retires nothing.

HN claims carry their own rule version (`hn_claims.HIRING_CLAIM_VERSION`,
`hn-header-v1`) instead of the first-party classifier's, and only a revision
read under the same version can retire one (section 9's rule), so a change
to either set of rules never retires the other's signals. A reappearing
post is handled as before: observing it again clears `removed_at`.

### End-to-end validation (2026-10-26)

The production job code (`scripts/run_hn_intake_once.py`, which runs
`build_intake().run()` once) against the real API, the real company sites,
and a disposable database migrated to head
(`docs/signals/validation/evidence/hn-intake-e2e-2026-10.json`, counts only):

- **Run 1.** No thread tracked, so the latest was looked up and adopted:
  October 2026, 25 days old, so its first poll was the final pass. 319
  ids, 264 live posts recorded, 55 deleted; 234 decisions - 131 resolved,
  68 rejected, 35 ambiguous - and 131 signals. 322 requests to HN, 126 s,
  outcome `succeeded`, thread closed.
- **Hand review.** All 131 resolved decisions checked against the post and
  the site: none is the wrong company. Three rest on leading words and are
  right but worth knowing: "Radar Labs" is radar.com ("Radar"), "Tenki
  Cloud by Luxor Tech" is tenki.cloud ("Tenki"), and "Cisco ThousandEyes"
  is cisco.com ("Cisco") - a subsidiary's post lands on its parent.
- **Run 2.** The thread is closed, so the run looked for a newer one (2
  requests), found none, and did nothing.
- **Read path.** `list_company_signals` returns the stored signal with its
  provenance (`self_posted_third_party_site`, `excerpt_in_fetched_post`,
  `unverified`), the post time as `provider_item_time`, the post URL and the
  header as evidence.

Two read-side gaps found here - every HN signal `recency_unconfirmed`, and
no HN entry in `coverage` - were closed by slice 9 ("Currency", "Coverage")
and checked live on the same database
(`docs/signals/validation/evidence/hn-read-side-2026-10.json`): with the
thread re-read under `hn-header-v2`, 132 signals carry `thread_month`, the
posthog.com signal is `current` (45-day window) and comes back with
`current_only`, the 35 ambiguous decisions were retried (2 more resolved,
both checked by hand), and a post deleted on HN since the first run
retired its signal as `source_removed`.

### Coverage

`GET /v1/company-signals` lists, after the domain's own collections, the
feeds read for every company, with `scope: "feed"` (company collections are
`scope: "company"`, the default). For `hn_hiring`
(`hn_threads.feed_coverage`): the latest poll's start, outcome and failure
code, the latest poll that read anything (`last_usable_at`), and the latest
closed thread (`last_complete_at`). No entry until a poll has started. A
feed entry and no `hn_hiring` signal for the domain means none was found
in what the feed read.

### Slices

| # | Slice | State |
|---|---|---|
| 1 | Parser and offline measurement | built |
| 2 | Reader: official API through `SafeFetcher`, exact host, budget, size cap | built |
| 3 | Mentions and identity resolutions (migration), new `claim_source` values | built |
| 4 | Matching: link -> homepage -> the site's own name must match the post | built |
| 5 | Recording: posts, mentions, decisions and signals (`HnPostRecorder`) | built |
| 6 | Intake job: schedule, thread progress, flag (default `false`), new posts only, final pass retries ambiguous decisions | built |
| 7 | Retiring signals: deleted posts, edits whose final decision no longer makes the claim | built |
| 8 | Live validation end to end on a disposable database, reviewed by hand | done |
| 9 | Read side: dated by the thread's month (45-day window), HN coverage in `/v1/company-signals` | built |
| 10 | Job stories (`/v0/jobstories`), below | built, validated live 2026-11-14 |

### Funding index (2026-11-14)

`funding_rounds` merges funding signals, from any provider, into one row
per round (`app/domain/funding.py`, `app/db/funding_rounds.py`,
`app/services/funding_index.py`). Same company, dates within 45 days, and
amounts within 20% when both are stated make one round. The stage and
US-dollar amount come only from the report's words. The round's date is
the best-dated report's, the earliest among equals. Built by
`refresh_funding_index` (minutes 11 and 41, fixed job id, off unless
`FUNDING_INDEX_ENABLED`), from a stored position, so it is safe to repeat.
`funding_round_sources.signal_id` is a plain id: no table outside the
signal tables references them. A round reads only while an active signal
reports it. `GET /v1/funding-rounds` (signals read scope) returns rounds
newest first, each with its sources and the company's open roles from the
job index (up to 20, in discovery's posting shape).

### Investor portfolios (2026-11-14)

inroad-docs `proposals/investor-portfolios-2026-11-14.md`. Investors'
own portfolio pages, read weekly, give investor-backed companies with their
websites:
- **Registry and readers.** `app/domain/investors.py` is a reviewed list:
  each investor's page and reader, robots.txt checked when added.
  `app/discovery/portfolio_page.py` has the two readers:
  - `links`: the deepest container holding at least 60% of the page's
    outbound links (the grid, not the footer);
  - `script`: objects with a name and a website in the page's own script
    bundle.

  Platform and social hosts are never companies. A "sold or closed" word
  ("EXITED", "acq. by") drops a card, unless it is on 80% or more of the
  cards (template text: venturesouq.com).
- **Reads** (`app/services/portfolio_intake.py`, `portfolio_entries`,
  `investor_reads`):
  - robots.txt first;
  - the first read is the baseline, with investment dates unknown;
  - a later entry is new, and starts a funding round dated "observed";
  - an entry is gone after two complete reads a week apart lack it;
  - a read under half the last count is "suspect" and changes nothing.
- **Company sites.** Before reading a company's home and careers pages,
  its own homepage redirect is followed once (`site_domain`: alan.eu is
  alan.com). The job boards found are scanned into the job index under
  that domain.
- **Reads out.** `GET /v1/company-backers?domain=` (signals read scope),
  and `backed_by` on funding rounds. A label only: it never changes a
  match.
- **Schedule.** `intake_portfolios`, daily at 04:23, fixed job id, off
  unless `PORTFOLIO_INTAKE_ENABLED`. `scripts/run_portfolio_intake_once.py`
  runs it by hand.

### Job stories (2026-11-14)

HN's own job posts, placed by YC companies and titled "Acme (YC W25) Is
Hiring a Founding Engineer": a founder's present-tense statement, with a
link. Part of the inroad-docs proposal `hiring-intent-2026-11-07.md`
(phase 1).

- **Reading.** `/v0/jobstories.json` lists about the last two months (31
  stories on 2026-11-14, one every two days or so). Every run reads the list
  and every story on it (`HnClient.job_story_ids`, `job_posts`): about 32
  requests, so an edit or a deletion is seen within a run. Same host pin,
  budget and stopping rules as the thread.
- **Parsing** (`hn.parse_job_post`). Only a live `job` item with a title.
  The company is what the title names before "is hiring"
  (`_company_name`, so "(YC W25)" is stripped and role-like names refused);
  a title without "is hiring" is `no_header` and never matched. Links: the
  story's own `url` first, then links in its text.
- **Recording.** The same recorder, matcher and tables as thread posts;
  provider `hn_hiring`, source kind `community_post`. The claim is dated by
  the day it was posted (`relative_to_publication`, day precision: "is
  hiring" is said of then), so it takes the `hiring_announcement` window.
  Its rule version is `hn-job-v1` (`hn_claims.JOB_STORY`), never the
  thread's, so neither retires the other's claims. A story the API reports
  deleted retires its signals; one that only drops off the list is old, not
  gone.
- **Schedule.** `intake_hn_jobs`, every 3 hours at minute 47, fixed job id
  `hn-job-intake`, off unless `HN_JOB_INTAKE_ENABLED` (default `false`).
  `scripts/run_hn_job_intake_once.py` runs it by hand.
- **Live run, 2026-11-14** (dev database): 31 stories, 32 requests; 10
  resolved, 19 rejected, 2 ambiguous. All 10 checked by hand against the
  story and the site: none wrong. Of the rejections, 13 link only to YC's
  own company pages and 4 only to an ATS board, neither of which can name
  the company's site; 2 are named differently on their site than their
  domain suggests ("Autonomous" on atg.science, "Zettascale" on zscc.ai)
  and the leading-words rule refuses them, as designed.
- **Not done.** Launch HN posts: measured at one in the week of front-page
  stories the API lists, found only by reading about 600 items a day, for
  the weakest kind of evidence; left out. YC company pages (13 of 31
  stories link only there) name the company's website and would resolve
  most of the rejections; reading them is a new host and a scope decision.
