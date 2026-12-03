# Company signals (PR #7) - Stage 6 validation and audit report

> The raw evidence files this report cites (`evidence/`) are not kept in the public
> repository: they held real companies' crawl output. The counts and conclusions below
> are the record; rerun the scripts named here to regenerate the files locally.

| | |
|---|---|
| Date | 2026-10-21; live first-party requests 09:34-09:41 UTC |
| Scope | `inroad-sourcing` only. Nothing enabled: every `SIGNAL_*` flag is `false`, ATS flags untouched |
| Evidence | `evidence/first-party-run1.json` (automated), `evidence/first-party-review.json` (judgments), `evidence/gdelt-offline.json` (offline) |

## 1. Bottom line

- **Merge (disabled code): GO.** The gates in DESIGN.md section 15.1 are met.
- **Production enablement: NO-GO.** Of the seven gates in DESIGN.md section 15.3, none is met. In particular:
  - the precision judgments below are an AI-assisted first pass by Claude, not a human review, and do not satisfy the human-review gate (gate 3);
  - GDELT's live validation is deferred;
  - the endpoint has no access control;
  - **R1 is unresolved:** the discovery fallback fetches robots.txt-declared sitemaps even in disallowed paths (section 5). It is production gate 7, not fixed by this PR.
- **First-party works mechanically on real sites.**
  - 11 of 14 sites yielded sources.
  - Zero robots.txt violations by the provider's own requests.
  - Request accounting is exact (wire = budget on 13 of 14 sites; on the other, budget = wire + 1).
  - Attribution of the 29 candidates was correct in every case (AI-reviewed).
- **The run found problems, all now fixed.** Live data surfaced three precision problems that the unit tests had not:
  - listing pages read as articles;
  - a count read as a product name;
  - retrospectives read as news.

  The adversarial audit found 36 distinct defects across four areas, 3 of them high, plus one note. One of the 36 predates PR7: redirect responses were never closed. Every verified in-scope defect is fixed, with a test and a mutation check, or recorded as an accepted risk.

## 2. Method and conduct

**First-party, live.** `scripts/validate_signal_provider.py` runs the production `FirstPartySignalProvider` (same policy, the 40-request ceiling, the same `SafeFetcher` and SSRF-safe transport) for each domain:
- it writes to no database;
- requests are sequential, with a 1 s pause before each;
- it ran against 14 public sites chosen for diversity: large SaaS (stripe, cloudflare, datadoghq, okta, twilio, mongodb, elastic, hashicorp), developer tools and startups (posthog, supabase, linear), fintech (plaid), automotive (rivian) and retail (patagonia).

Volume and data handling:
- **223 requests in total**, an average of 16 per site and a maximum of 33; 359 s wall time.
- Page text (titles, excerpts) went only to a review file **outside the repository**. The committed evidence is counts plus structural examples (signal type, rule, basis, date basis, URL path, a 12-hex title hash).
- One extra `curl` fetched `www.elastic.co/robots.txt` to confirm finding R1.

The User-Agent points to `https://inroad.ai/bot`, which does not exist yet (gate 4).

**GDELT: no request was made.** See section 4.

**What a reviewer judged versus what was measured.** Section 3.1 is automated measurement. Section 3.2 holds judgments, made by Claude as an AI-assisted first pass from the review file, and is labelled as such everywhere. A human reviewer must confirm or correct them, over a larger sample, before gate 3 can be met.

## 3. First-party results

### 3.1 Automated measurements

| Measure | Result |
|---|---|
| Outcomes | partial 10 (9 `item_limit_reached`, 1 `deadline_exceeded`), no_sources 2 (okta, patagonia), succeeded 1 (posthog), failed 1 (hashicorp: HTTP 429 on the homepage, bot protection) |
| Sites with sources found | 11 / 14; 49 sources (44 listing pages, 5 feeds), 28 read (4-source cap per run) |
| Feeds | found on 4 / 14 sites, all by `<link rel="alternate">` autodiscovery; parsed without error on all 4 |
| Discovery path | every site used the reduced discovery fallback (no stored discovery or registry in a fresh run) |
| Items | 336 seen, 185 observed (109 feed entries, 76 pages), 72 outside the 365-day window |
| Publication date | 153 / 185 items (83%): feed 109, JSON-LD 43, `<time>` 1; none on 32 |
| Classification | 29 candidates from 24 items; 138 items unclassified, 23 with event language but no established participant |
| Candidates by type | product_launch 19, partnership 5, acquisition 3, leadership_change 2 |
| Participant basis | named subject 22, first-person statement 7 |
| Event dates | 2 / 29 (both "today", relative to a real publication date); 27 none |
| Read-time freshness | undated 13, stale 8, `recency_unconfirmed` 7 (24%), current 1 |
| Requests | 223 on the wire, 224 charged to budgets. plaid: one request charged, then cut off by the deadline before it was sent. Accounting never under-counts |
| Redirects / repeats | 45 redirect responses; 36 repeated requests, from the discovery fallback re-reading the homepage and robots.txt |
| Retries | none observed (no 502/503/504) |
| Limits | `item_limit_reached` on 9 sites, the 60 s deadline on 1 |
| robots.txt (provider) | read on 13 sites (all 200). **0 violations** across all provider requests, re-checked independently against the robots.txt each run received |
| robots.txt (discovery fallback) | **1 violation** (elastic.co): a `Sitemap:` URL its robots.txt both declares and disallows (R1) |
| Requests before robots.txt | 29: the homepage that establishes the site, plus bare-host redirect hops to `www.` (accepted, R7) |
| X-Robots-Tag | on 16 responses (okta 3, supabase 13); 0 items from a page whose header said noindex/none/nosnippet/noarchive |
| Company names for GDELT | none on 5 sites (elastic, hashicorp, linear, rivian, patagonia): GDELT would be `identity_unavailable` there |
| Duration | 1.3-60 s per site, 26 s average including the 1 s/request pause |

### 3.2 Judgments (AI-assisted first pass; requires human confirmation)

These judgments cover all 29 candidates (`evidence/first-party-review.json`).

| Judgment | Count |
|---|---|
| Attribution correct (the company is the event's participant, right role) | **29 / 29** |
| Signal type correct | 28 / 29: "Datadog Launches 100+ Capabilities", a count read as a product |
| Subject exact | 27 / 29: the one above, plus "Link" for "Link wallets" |
| Retrospectives (an old event recounted) | 2: "in 2020, we introduced...", "Last year, we introduced..." |
| From a listing page, not an article | 7, of which 4 duplicate an article that was also read |
| Falsely presented as current | **0**: the one `current` signal ("Today we're launching MongoDB Agents") is correct |
| Event dates correct where extracted | 2 / 2 |

No customer, partner or third-party event was attributed to the host company. The classifier v2 fixes from the audit (testimonials, hearsay, possessives) were in effect for this run.

**Fixes from this run** (re-checked offline against the same 29 candidates, with no new requests):
- **Nested listings are no longer read as articles:** a path whose segments are all listing words or years. This removes the 7 listing items and the 4 duplicates.
- **A product or counterparty name must contain a letter:** "100+" is refused.
- **Retrospective markers before a match refuse the claim:** "last year", "years ago", "back in", "previously".
- **A bare "in 2020" dates the event to that year,** so it reads as stale.

Ten of the 29 candidates change. The 19 that remain all have correct attribution and type.

### 3.3 Interpretation

**What the data supports:**
- Attribution, which is the dangerous error class, held on real pages.
- Robots handling and request accounting are exact.
- Nothing stale was presented as current.

**What it does not support yet:**
- **Recall:** 29 candidates from 185 items, with only 4 feeds and a 4-source/12-fetch cap. Most runs end `partial`.
- **Freshness:** 45% undated and 24% `recency_unconfirmed`, so most true signals will not read as current. That is intended conservatism, but consumers must understand it.
- **Sample size:** 14 sites and 29 candidates cannot establish precision. Gate 3 needs a larger, human-reviewed sample.

## 4. GDELT

**Terms reviewed** ([gdeltproject.org/about.html](https://www.gdeltproject.org/about.html), 2026-10-21). What that page states, and no more:
- GDELT's datasets are "available for unlimited and unrestricted use for any academic, commercial, or governmental use of any kind without fee".
- "Any use or redistribution of the data must include a citation to the GDELT Project and a link to this website".

What it does **not** establish:
- whether those terms cover DOC API responses;
- any right in the third-party headlines and URLs those responses carry, which belong to their publishers.

This is not a legal review. Licensing and retention sign-off remains production gate 2.
- The DOC 2.0 API documentation ([launch post](https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/)) gives the 3-month search window and the 250-record maximum, but **no rate limit or acceptable-use terms for the API**.
- A "one request every 5 seconds" limit appears only in a third-party source.

**Decision: no live request.** GDELT's own page does not restrict use, but its operational limits are not officially documented. Under this stage's rule, limits that remain unclear mean offline fixtures and validation marked **incomplete**. The production policy (1 request per 6 s, a 15-minute cooldown after a 429) already exceeds the unofficial figure.

**Offline results** (`scripts/validate_gdelt_offline.py`: production provider and production `RedisRateGate` on real Redis, scripted responses):

| Check | Result |
|---|---|
| Malformed JSON | `failed / malformed_content`, 1 request |
| HTML error page with 200 | `failed / unsupported_content` |
| 429 | `failed / rate_limited`; the cooldown is set |
| 500 | `failed / provider_unavailable` |
| 502, then 200 | retried through the gate, `succeeded`, 2 requests |
| Partly malformed records | `partial / malformed_content`, valid records kept |
| `{"articles": []}` / `{}` | `succeeded`, 0 items. `{}` = "no results" is an **assumption pending the live probe** |
| A failure reported as an empty success | never (other than the two cases above) |
| Pacing (3 runs back to back) | 6.0 s and 6.0 s between requests, by Redis TIME |
| A run during the cooldown | refused by the gate with **0 requests** |
| Request ceiling | ≤ 2 per run in every case |
| Identity, 24 labelled **synthetic** headlines | 10 / 10 expected claims, 0 / 14 false positives, including title case, possessives, a longer name, hearsay, charity, rivals and suppliers |
| Provenance | always `third_party_report` / `provider_metadata_only` / `unverified` |
| Record URLs fetched | 0; no event date from `seendate` |

**Not measured, and only a live probe can measure it:**
- real-world identity precision with ambiguous names (synthetic headlines test the rules, not GDELT's coverage);
- real empty-versus-error behaviour;
- real 429 thresholds.

**GDELT validation is incomplete.**

## 5. Adversarial audit

Four independent read-only reviews covered the whole PR diff: network, persistence, concurrency/flags, and API/provenance. Every finding was verified against the code before it was acted on.

### Fixed (ranked)

| # | Severity | Finding | Fix |
|---|---|---|---|
| N1 | High | A homepage redirect to another host (acquirer, platform) made that host "the company's site"; its first-person posts were attributed to the requested domain | Homepage pinned to the domain and `www.`; a discovery root on another site is refused (`redirect_rejected`) |
| A3 | High | "Acme Acquired By Globex" → Acme acquired a fictitious "By Globex" | Title-case prepositions and titles are not names |
| A4 | High | "Globex acquires Acme's unit" / "...Acme Health" → Acme was acquired | The alias must be the whole object |
| N4 | Medium | JSON-LD on any page (a partner story) added another company's name as an alias and GDELT query name | Names from the homepage only |
| N2 | Medium | robots.txt checked on the first URL only, never on redirect hops | `SafeFetcher(allow_redirect=...)`; the provider checks every hop |
| N3 | Medium | The discovery fallback ran before signal robots.txt was read | Homepage and robots.txt first; discovery only if both allow it |
| A6/A7/A8 | Medium | Charity, "reduced staff turnover", "expanded to Windows", "Kubernetes support", testimonials ("..., says X", "since switching to Acme, we..."), and hearsay after the match all became claims | Classifier v2 rules; `<blockquote>`/`<figure>` treated as boilerplate |
| A5 | Medium | "Hires Former Globex CEO John Smith" → person "Former Globex" | A person name never starts with a title word |
| A1/A2 | Medium | A forged cursor (non-string id, an extreme UTC offset) → 500 | Validated and normalized → 422 |
| C1 | Medium | `logger.exception` logged exception text (URLs, SQL parameters) | `exception_fields()`: class and code location only |
| C2 | Medium | An error taking GDELT's lease after first-party committed failed the whole run and lost its report | Errors are contained per provider |
| P1 | Medium | Head tables guarded against DELETE only, so domain, type and URL could be rewritten | Migration `0e7063f774f7`: `signal_head_guard` (fixed identity columns, observation windows may only widen) |
| P2 | Medium | The guard function had no fixed `search_path` | `SET search_path = pg_catalog, pg_temp` on every guard |
| P4 | Medium-low | A stale copy of a run could take its successor's lease | Lease acquire fenced on the run claim (attempt, running, unexpired) |
| C3 | Low-medium | A cancelled or timed-out run kept its leases for 5 min, so the next run was `collection_in_progress` | Leases released on cancellation |
| P3 | Low-medium | Observation windows and purge times could be rewritten freely | `widen_min` / `widen_max` / `set_once` guard rules; two unreachable `to_null` exceptions removed |
| N5 | Low-medium | CPU-bound parsing blocked the event loop (8 MiB page: 8.3 s); feeds built every entry | Parsing moved to a thread; feeds stop at `max_entries` |
| C4/C5/C6 | Low | Timed-out work not awaited; failed collections reported as `persistence_failed`; arq's kept result blocked sweep re-enqueue for up to 1 h | Bounded settle; correct verdict; job ids per sweep tick |
| P5/P6/P8 | Low | Redelivery reported `lease_lost` rather than `already_applied`; no TRUNCATE guard; sweep queries unindexed | Fixed, plus partial indexes |
| A9/A11, N6/N8/N9, P10 | Low | Unbounded evidence per signal; IP literals accepted as domains; robots.txt applied across `www.` variants; feeds with a BOM or comment rejected; http feed links dropped; downgrade message mismatch | All fixed |
| - | Low (pre-existing) | `SafeFetcher` never closed a redirect response opened with `stream=True` | Closed before following the redirect |
| C7 | Note | Heartbeats never fired under the production timings | Renewal at most every 20 s (lease) / 30 s (claim) |

### Open risks, not fixed in this PR (DESIGN.md section 16)

Each is acceptable for merging disabled code. Each that names a gate blocks production until that gate is met.

| # | Risk | Status and gate |
|---|---|---|
| R1 | The discovery fallback (shared research code) fetches every robots.txt-declared `Sitemap:` URL, on any host and under any Disallow. Verified in code: `robots_parser.py` reads only `Sitemap:` lines; `website_discovery.py` has no Disallow check or host pin for sitemaps; no test covers it. Seen once live (elastic.co) | **Unresolved. Production blocker: gate 7.** Fixing it changes the research pipeline, which is out of PR #7's scope: either the fallback honors Disallow and the site boundary, or signals stop using it |
| R2 | Access control: anyone who can reach the service can start runs (each up to 40 outbound requests; a new `request_id` is always a new run) | Production gate 6. No bespoke auth was added |
| R3 | Cross-variant redirects are refused (`acme.com` ↔ `www.acme.com` mid-site). cloudflare: 1 source lost | Correct per RFC 9309 (robots.txt is per host); coverage cost measured |
| R4 | The keyset pages over a column that can move earlier, so a duplicate can appear across pages (never a skip) | Consumers deduplicate by `id` |
| R5 | `description` and `event_date_evidence` survive an excerpt purge | Retention tooling, gate 2 |
| R6 | Heads remain mutable by an owner role; triggers bind only with role separation | Gate 1 |
| R7 | The homepage and bare-host redirect hops precede robots.txt (29 requests in the run) | Needed to establish the site; content from a disallowed homepage is refused |

## 6. Stage 5 risks

**`current_only` pagination.** Fixed. The filter runs in SQL from `CurrencyBounds`, which is derived from the same policy as `assess_currency`, and a parity test holds them together across window edges, precision straddling, future, scheduled, implausible publication, metadata-only and invalidated. Pages are full until the last.

**Reuse on retry.** Fixed. Summary schema v2 reports, per provider:
- `data: collected | reused_this_run | reused_earlier_run | none`;
- `data_collected_at`.

It also gives run-level `providers_collected` and `providers_reused`.

**Access control.** Assessed in R2 and made production gate 6:
- caller authentication (A-03), or an ingress allow-list plus a per-caller rate limit;
- the service never public.

## 7. Verification

- **Full suite:** 1,629 passed and 0 failed, on two consecutive clean runs (real Postgres and Redis, bytecode cleared). Ruff, format check and mypy are clean.
- **Alembic:** single head `0e7063f774f7`. On the dev database: the full PR7 downgrade to `463f4babba4f`, then upgrade to head, then `check`, all clean. On the test database, `check` is clean. The scratch-database round-trip test also passes.
- **Mutation testing:** 34 targeted mutants for the Stage 6 invariants (classifier rules, host and robots pinning, lease fencing, idempotency, provider isolation, log sanitization, read-path bounds, sweep ids, parsing), using the bytecode-safe harness. All are killed. The one survivor on the first pass exposed a vacuous test: a "$250,000" amount the rule never matched. That test was fixed.
