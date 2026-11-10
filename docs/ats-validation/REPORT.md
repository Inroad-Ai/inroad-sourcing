# ATS provider validation report - Greenhouse, Lever, Ashby

> The raw evidence files this report cites (`evidence/`) are not kept in the public
> repository: they held real companies' crawl output. The counts and conclusions below
> are the record; rerun the scripts named here to regenerate the files locally.

| | |
|---|---|
| Date | 2026-10-20, live requests 13:53-14:05 UTC |
| Branch | `fix/ats-ingestion-hardening`. Validation itself changed no production code; the follow-up audit fixed D1 and D2 (section 6) |
| Scope | `inroad-sourcing` only |
| Purpose | Evidence for whether any flag in `app/ats/capabilities.py` may be set `True`. **No flag was changed. `JOB_INGESTION_ENABLED` is unchanged (`false`).** |

## 1. Bottom line

**Nothing was enabled.** The evidence supports two flags *conditionally* and does not
support the rest. Separately, the run found **two defects/gaps that matter more to
ingestion than to the flags**: Greenhouse descriptions are stored as escaped markup, and
one of the three representative large boards (Ashby) is rejected by the production size cap.

| Capability flag | Provider | Recommendation |
|---|---|---|
| `total_field_verified` | Greenhouse | **CONDITIONAL GO** (conditions in section 7) |
| `end_of_list_by_empty_page` | Lever | **CONDITIONAL GO** (global region only) |
| `single_response_complete` | Greenhouse | **NO-GO** (not needed; the total check is the stronger proof) |
| `single_response_complete` | Ashby | **NO-GO** (no total to cross-check) |
| `empty_listing_authoritative` | all three | **NO-GO** (an empty-but-existing board was never observed) |
| `id_fallback_from_url` | Ashby | **NO-GO** (not needed: `id` present on 976/976 entries) |

## 2. Method, limits and conduct

**What was run, in order**

1. `scripts/validate_ats_provider.py`, **unmodified**, on `greenhouse/gitlab`, `lever/palantir`, `ashby/openai`.
2. A new, separate `scripts/validate_ats_provider_extended.py` to cover what (1) cannot (section 3).
3. Three `curl` calls for response headers (rate-limit / caching / redirect), using the crawler's user agent.
4. Offline re-analysis of the cached bytes (zero requests), including a test of the proposed remedies against real data. This is now reproducible: `scripts/analyze_ats_validation_cache.py` -> `evidence/offline-analysis.json`.

**Conduct.** All endpoints are the providers' public, unauthenticated job-board APIs. No account,
no credentials, no authenticated or restricted content. **No job pages were fetched** (only the JSON
listing APIs), so `job URLs` were checked structurally, not by visiting them. Requests were sequential;
the extended probe paused 1.5 s between requests, capped itself at 40 requests per board, and was
built to stop on any 429/5xx. **No 429 or 5xx was ever returned** (only 200 and 404).

**Volume.** About **45 GET requests** in total: committed script 13 (Greenhouse 3, Lever 7, Ashby 3);
extended probe 29 (gitlab 4, stripe 3, databricks 2, palantir 12, spotify 4, openai 1, ramp 3);
curl 3. The largest single download was 13.5 MB (decoded; about 1.4 MB gzip). The committed script
sends its 3-7 requests back-to-back with no pause; the extended probe does not.

**Data handling.** Raw responses were cached **outside the repository**. Only aggregate facts (counts,
types, host names, value distributions) are in `evidence/`. No job text is stored.

**Methodology caveat found and fixed mid-run.** The first offline replay served response bodies
uncompressed, so a 9.9 MB Greenhouse body hit the 8 MiB *wire* cap and looked like a failure
(Databricks). Real providers gzip (confirmed for Greenhouse), so the replay now serves gzip and all
evidence was regenerated from the cache. The `requests_made: 0` in the final `evidence/extended-*.json`
files is therefore the cache re-run; the real live-request counts are the ones above.

## 3. What each script actually tests

### 3.1 `validate_ats_provider.py` (as run; fixed afterwards, see D1)

| Provider | Requests | Observes (prints; a human compares) |
|---|---|---|
| Greenhouse | 3 | One listing `?content=true`: entry count, raw `meta`, whether `first_published` / `company_name` appear, `id` types; same listing with token case swapped; a random nonexistent board |
| Lever | 7 | Un-paged listing size and `createdAt`; `limit=1000`; `limit=5`; `skip=1000000`; case-swapped token; nonexistent board |
| Ashby | 3 | One listing: entry count, `id` presence, `id` vs the UUID in `jobUrl`, `isListed:false` count; case-swapped token; nonexistent board |

**Does not test:** a full pagination walk or duplicates; the exact terminal boundary; `meta.total` vs entries;
ID uniqueness/charset; job URLs; redirects; description encoding; headers; stability between fetches.
**It also had a defect (D1, section 6), fixed in the audit:** a failed fetch was reported as an empty board. The run reported here used the pre-fix version.

### 3.2 `validate_ats_provider_extended.py` (new; validation tooling only)

Fetches through the service's `SafeFetcher` (exact-host, https-only, SSRF-checked) with relaxed
*capture-only* size limits, then computes the comparisons itself and **replays the captured bytes through the
real adapters** (no network): with default capabilities, and as an in-memory what-if with every capability granted.
It covers: Lever full walk + exact terminal page + second walk; `meta.total` equality; ID type/uniqueness/charset;
URL scheme/host/id-in-URL/stored-by-service; redirects; token casing; description markup before and after the
service's normalization; enum values against the service's mappings; timestamps against the year range; and the
production size caps against real sizes.

## 4. Provider-by-provider evidence

Legend: **Result** = PASS (matches what the flag needs), FINDING (notable, not a flag blocker), DEFECT, UNKNOWN.
Evidence files are under `docs/ats-validation/evidence/`.

### 4.1 Greenhouse - boards `gitlab` (231 jobs), `stripe` (727), `databricks` (900)

| Test case | Observed | Evidence | Result | Unresolved |
|---|---|---|---|---|
| Pagination | None. One response holds the whole list: 231 / 727 / 900 entries, non-round counts, no `page` mechanism needed | `extended-greenhouse-*.json` | PASS (no truncation seen up to 900) | A hidden cap above 900 cannot be excluded |
| Total-count semantics | `meta.total` equals entries on all three boards (231=231, 727=727, 900=900) | same | PASS | `total` may not be independent of the list (a truncated list with a truncated total would still match); **no independent ground truth was checked** |
| Terminal page | n/a (single response) | - | n/a | - |
| IDs | `id` is an integer; 1,858/1,858 present, unique, accepted by the service's charset; `internal_job_id` differs from `id` | `extended-*` `ids` | PASS | - |
| Job URLs | 100% https and stored by the service. `gitlab`: all on `job-boards.greenhouse.io`; `stripe`, `databricks`: all on the **company's own domain** with a `gh_jid` query. Every URL contains the job id | `job_urls` | PASS | URLs not visited |
| Redirects | None: 0 requests ended on a different URL; curl `redirect_url` empty | `fetch`, `headers-curl.txt` | PASS | - |
| Token casing | **Case-insensitive**: `GITLAB` and `STRIPE` returned the same ID set as `gitlab` / `stripe` | `token_case` | FINDING | 2 boards only |
| Empty / not-found | Nonexistent board: **404**, JSON body (38 bytes) | `script-greenhouse-gitlab.json` | FINDING | **An existing board with zero jobs was not observed** |
| Unpublished jobs | Not observable: only published jobs are exposed by design | docs | UNKNOWN | - |
| Description encoding | **`content` is entity-escaped HTML in 100% of entries** (1,858/1,858 contain `&lt;`, none contain a literal `<`). After the service's normalization **1,858/1,858 still contain `&lt;`/`&gt;`** | `description_raw`, `description_after_normalization` | **DEFECT (D2)** | - |
| Dates | `first_published`, `updated_at` present and in range on every entry | `first_published` | PASS | - |
| Stability | Two fetches of `gitlab` seconds apart: identical ID set | `stability_second_fetch` | PASS | Changes over hours/days not observed |
| Size vs caps | 3.6 / 5.7 / **9.9 MB** decoded (29% / 45% / **78%** of the 12 MiB cap); gzip ~9x smaller | `sizes` | PASS | A Greenhouse board of ~1,150+ jobs would exceed the cap |
| Headers (from the board-info endpoint) | HTTP/2, `content-encoding: gzip`, weak `ETag`, `cache-control: max-age=0, private, must-revalidate`; **no rate-limit headers** | `headers-curl.txt` | FINDING | Actual rate limits unknown |
| Adapter replay | Default capabilities: `incomplete / unverified_provider_behavior` (as designed). What-if all capabilities: `complete`, 0 dropped | `adapter_replay` | PASS | - |

### 4.2 Lever - boards `palantir` (309 jobs), `spotify` (81)

| Test case | Observed | Evidence | Result | Unresolved |
|---|---|---|---|---|
| Default paging | **None**: a request with no `limit` returns all 309; `limit=1000` also returns 309 | `script-lever-palantir.json` | FINDING | - |
| Pagination | `limit=100` walk: pages `[100,100,100,9,0]` (palantir), `[81,0]` (spotify); union equals the un-paged listing; **0 duplicates**; no short page before the end | `walk` | PASS | - |
| Terminal page | **Empty `200` at exactly `skip=309`** (and `skip=1000000` also `[]`/200); the last non-empty page is short (9), so "short page = end" would have been valid here, but only "empty page" is relied on | `walk`, `script-*` | PASS | EU region (`api.eu.lever.co`) **not tested** |
| Ordering | Deterministic: identical order between two walks and vs the un-paged listing. (Not by `createdAt`.) | offline re-analysis | PASS | - |
| Stability | Two full walks back-to-back (about a minute apart): identical IDs and identical content | `stability_second_walk` | PASS | Mid-walk mutation not observed |
| IDs | UUID strings; 390/390 unique and accepted by the charset | `ids` | PASS | - |
| Job URLs | `hostedUrl`, `applyUrl`: 100% https, on `jobs.lever.co`, contain the id, stored by the service | `job_urls_*` | PASS | URLs not visited |
| Redirects | None observed | `fetch` | PASS | - |
| Token casing | **Case-sensitive**: `PALANTIR` and `SPOTIFY` return **404** | `token_case` | FINDING | 2 boards only |
| Empty / not-found | Nonexistent board: **404**, JSON body (41 bytes) | `script-lever-palantir.json` | FINDING | Existing-but-empty board not observed |
| Unpublished jobs | Hidden by design; not observable | docs | UNKNOWN | - |
| Description encoding | `descriptionPlain` has no markup (0/390); HTML `description` has tags (390/390). The adapter prefers plain: 0 residual markup after normalization | `description_*_raw` | PASS | - |
| Description **coverage** | `descriptionPlain` averages ~2,000 chars but `lists[]` (responsibilities / requirements) average ~2,100 and `additionalPlain` ~3,500; 306/309 have `lists[]`. The adapter ignores both, so **descriptions hold roughly a quarter of the posting text** | offline re-analysis | FINDING (product decision, D5) | - |
| Enums | `workplaceType` hybrid/onsite/remote all map. `commitment`: `Full-time`, `Internship` map; **`Permanent` (75), `Fixed-Term`, `Short Term`, `Full Time Contractor` do not** -> `employment_type` NULL for ~21% | offline re-analysis | FINDING (D6) | - |
| Dates | `createdAt` present and in range on all 390 | `created_at` | PASS | - |
| Size vs caps | palantir: 6.0 MB for the whole list (48% of the cap), **but the service reads ~2 MB pages**, so the per-response cap is not the constraint | `sizes` | PASS | - |
| Headers (from `limit=1`) | HTTP/1.1, weak `ETag`, **no rate-limit headers**; no `content-encoding` shown on that tiny response | `headers-curl.txt` | FINDING | Actual rate limits unknown |
| Adapter replay | Default: `incomplete / unverified_provider_behavior`. What-if: `complete`, 5 pages (palantir), 0 dropped | `adapter_replay` | PASS | - |

### 4.3 Ashby - boards `openai` (807 jobs), `ramp` (169)

| Test case | Observed | Evidence | Result | Unresolved |
|---|---|---|---|---|
| Pagination | None; the whole list is one response (807 / 169, non-round) | `extended-ashby-*.json` | PASS (no truncation seen) | **No total to cross-check**; a hidden cap above 807 cannot be excluded |
| Total-count semantics | The API exposes no total | - | n/a | Completeness cannot be proven from provider data |
| IDs | `id` present on **976/976**, UUID strings, unique, accepted by the charset; **equals the last segment of `jobUrl` in 976/976** | `ids`, `id_equals_job_url_last_segment` | PASS | - |
| Job URLs | `jobUrl`, `applyUrl`: 100% https, on `jobs.ashbyhq.com`, contain the id, stored by the service | `job_urls`, `apply_urls` | PASS | **Ashby builds `jobUrl` from a pattern; whether it resolves was not tested** (no page fetched) |
| Redirects | None observed | `fetch` | PASS | - |
| Token casing | **Case-insensitive**: `RAMP` returned the same 169 IDs as `ramp`; `OPENAI` returned a full (oversized) body | `token_case`, `script-ashby-openai.json` | FINDING | 2 boards only |
| Empty / not-found | Nonexistent board: **404**, `text/plain` body (9 bytes), not JSON | `script-ashby-openai.json` | FINDING | Existing-but-empty board not observed |
| Unpublished / unlisted | `isListed` is `true` on **976/976**; `isListed:false` never observed | `isListed_values` | UNKNOWN | The exclusion rule in the adapter is untested against real data |
| Description encoding | `descriptionHtml` (literal tags, all entries) **and** `descriptionPlain` (no tags) both sent on every entry; HTML-derived text is clean after normalization | `description_*_raw` | PASS | - |
| **Size vs caps** | `openai`: **13,466,048 bytes decoded = 107% of the 12 MiB cap** (gzip ~1.4 MB). Production returns `failed / response_too_large`. `ramp`: 2.9 MB (23%) | `sizes`, `adapter_replay` | **FINDING (D3)** | - |
| **HTML budget** | With the cap lifted, **232 of 807 `openai` descriptions were skipped** by the 5M-character HTML budget (the board's HTML totals 7.09M characters; `ramp` 1.59M is fine) | `description_after_normalization` | **FINDING (D4)** | - |
| Enums | `employmentType`: `FullTime`, `Contract`, `Intern`, `Temporary` all map. `workplaceType`: `Hybrid`/`OnSite`/`Remote` map; **246 of 807 `openai` entries have none** (provider-null) | `*_values` | PASS | - |
| Dates | `publishedAt` present and in range on all 976 | `published_at` | PASS | - |
| Stability | Two fetches of `ramp`: identical IDs | `stability_second_fetch` | PASS | `openai` not re-fetched (size) |
| Headers (from a 404) | HTTP/2, Cloudflare, **no rate-limit headers** | `headers-curl.txt` | FINDING | Actual rate limits unknown |
| Adapter replay | `ramp`: default `incomplete / unverified_provider_behavior`; what-if `complete`. `openai`: `failed / response_too_large` under production policy | `adapter_replay` | PASS / D3 | - |

## 5. Cross-provider summary

| | Greenhouse | Lever | Ashby |
|---|---|---|---|
| Paginated? | No | Optional (`skip`/`limit`); default returns everything | No |
| Independent total | `meta.total` | none | none |
| ID type | int | UUID string | UUID string |
| Token case | **insensitive** | **sensitive** | **insensitive** |
| Not-found | 404 JSON | 404 JSON | 404 text/plain |
| Job-URL host | provider or **company domain** | provider | provider (templated) |
| Content encoding | **entity-escaped HTML** | plain + HTML | HTML + plain |
| Redirects seen | 0 | 0 | 0 |
| Rate-limit headers | none | none | none |
| Largest board tested | 900 | 309 | 807 |

All **3,224** entries seen (Greenhouse 1,858 + Lever 390 + Ashby 976) had an identifier that was present, unique within its
listing, and accepted by the service's ID charset - so no `missing_identifier` or `duplicate_identifier` condition
occurred on real data, and **zero entries were dropped as malformed** in any adapter replay.

## 6. Defects and gaps found

Status after the pre-PR audit that followed this validation: **D1 and D2 are fixed** (with regression tests);
**D3-D6 are decisions** and are deliberately not changed. The numbers in D2-D4 are reproducible with
`scripts/analyze_ats_validation_cache.py` (output in `evidence/offline-analysis.json`).

**D1 - validation scripts could report a failed fetch as an empty board. FIXED.** *(tooling)*
Observed during the run: `ashby/openai` printed `entries: 0, entries_with_id: 0` while its case-swapped probe showed
`fetch_error: response_too_large`. The audit found the defect was wider than first reported, in **both** scripts: a failed
fetch, an HTTP 404, malformed JSON, a wrongly shaped body and a genuinely empty board were all printed as `entries: 0`,
and in the extended script a *failed* Lever walk even printed `equals_default_listing_count: true` (0 == 0).
*Fix:* every board section now starts with `listing_state` (`ok` / `empty` / `fetch_failed` / `http_error` / `malformed`);
numeric facts are withheld unless the state is `ok` or `empty`; a Lever walk only counts as `complete` if every page was
readable and it ended on a valid empty page (comparisons are `null` otherwise); adapter replay is skipped for an unusable
listing; the scripts exit 2 when the primary listing is unusable (3 when the probe stopped on 429/5xx or its request cap).
*Tests:* `tests/test_validation_scripts.py` (providers x scenarios, exit codes, throttle, request cap, 429/5xx stop,
cache behaviour, repo-cache guard, evidence-has-no-job-text). The earlier committed evidence for `ashby/openai` predates
this fix; its primary section's `entries: 0` should be read as `fetch_failed` (the extended probe's JSON is correct).

**D2 - Greenhouse descriptions were stored as escaped markup. FIXED.** *(adapter)*
`content` arrives entity-escaped (`&lt;p&gt;...`), contains no `<`, took the plain-text path, and the tags survived
(1,858/1,858 entries on three boards). *Fix:* `normalize.unescape_markup` (used only by the Greenhouse adapter) removes one
level of escaping **only** when the value has `&lt;` and no literal `<`, so real HTML that merely mentions `&lt;`, and plain
text, are untouched. On the real bytes residual markup goes 231/727/900 -> 0/0/0.
***Interaction to decide (D4):*** escaped content used to bypass the HTML budget; as real HTML it now counts against it.
`gitlab` (2.58M of the 5M-character budget) and `stripe` (3.59M) are unaffected, but **`databricks` needs 6.33M, so its last
194 of 900 descriptions are skipped on every scan** (deterministically, the tail of the listing) until the budget is raised.

**D3 - the 12 MiB decompressed cap rejects a real large Ashby board. DECISION.** `openai` is 13.47 MB decoded (107%).
The cap came from a memory model (JSON inflates ~9x; 2 concurrent boards => worst case ~216 MiB; test ceiling 256 MiB).

| Option | Cost | |
|---|---|---|
| (a) Keep 12 MiB; very large boards fail closed (`response_too_large`) | OpenAI-class Ashby boards (and Greenhouse boards above ~1,150 jobs) are not ingested | **Recommended for now**: safe, and the affected boards are the exception |
| (b) Raise to 16 MiB | Worst case ~288 MiB, above the 256 MiB test ceiling, which must be raised too | A memory-limit increase: needs ops sign-off, not a silent change |
| (c) One board at a time when a response is large | More code; slower scans | Reasonable if (a) proves too limiting |
| (d) Streaming JSON parse | Removes the inflation problem; largest change | The real fix if very large boards matter |

**D4 - the 5M-character HTML budget starves large boards. DECISION.** Ashby `openai` needs 7.09M characters (232 of 807
descriptions skipped); after D2, Greenhouse `databricks` needs 6.33M (194 of 900 skipped). The budget exists to bound
event-loop blocking (HTML parses at ~14 MB/s; worst measured pathological input 1.65 s per 5M characters).

| Option | Cost | |
|---|---|---|
| (a) Keep 5M | The two boards above lose ~21-29% of descriptions every scan (skipped ones never overwrite stored text) | Safe, lossy |
| (b) Raise to 8M | Worst-case single stall grows ~1.65 s -> ~2.6 s; realistic boards well under 1 s | **Recommended, together with D2's rollout**; covers both boards; needs sign-off as it loosens a safety limit |
| (c) Prefer Ashby `descriptionPlain` | Avoids parsing, but the stored text changes: 0/976 plain descriptions equal the HTML-derived text | A contract change, not a fix |
| (d) Parse off the event loop (thread) | Removes the stall; concurrency/cancellation complexity | Best long-term |

**D5 - Lever descriptions capture about a quarter of the posting. DECISION.** `descriptionPlain` averages ~2,000
characters on `palantir`, while `lists[]` (responsibilities/requirements) average ~2,100 and `additionalPlain` ~3,500 (306/309
entries have `lists`). Options: (a) keep `descriptionPlain` only (current); (b) assemble opening + body + `lists` +
`additionalPlain` -> ~3.8x more text per posting, still under the 20k-character cap, and it changes the stored contract.
**Recommendation:** (b), as a deliberate follow-up once a consumer needs full descriptions.

**D6 - employment-type values with no mapping. DECISION.** Lever `Permanent` (75), `Fixed-Term` (2), `Short Term` (2),
`Full Time Contractor` (1) and provider-null (3) normalise to `null` (83 of 390, ~21%); Greenhouse sends none; Ashby maps fully.
The `EmploymentType` enum has no `permanent` or `fixed_term` member, so mapping `Permanent` to `full_time` would assert
something the provider did not say. Options: (a) leave `null` (current; honest, lossy); (b) add enum members
(`permanent`, `fixed_term`) - the column is plain text with no CHECK, so no migration is needed, but it widens the contract;
(c) map to the nearest existing member (guesses). **Recommendation:** (a) now; (b) when a consumer needs it.

## 7. Capability decisions and conditions

Each flag is independent. "Condition" items are cheap and should be done *before* flipping; until they are, treat as NO-GO.

### Greenhouse `total_field_verified` - CONDITIONAL GO
*Evidence:* `meta.total` == entries on 3 boards (231, 727, 900), stable across fetches, no truncation at non-round sizes up to 900, IDs clean.
*Why not unconditional:* the total is not independently verified; boards above 900 are untested.
*Conditions:* (1) one **human** spot-check that a board's public careers page count equals the API total; (2) re-run the extended probe on a second day and on one board with more than 1,000 postings if one can be found.
*Not a prerequisite for this flag but required before enabling Greenhouse ingestion:* D2.

### Lever `end_of_list_by_empty_page` - CONDITIONAL GO (global region only)
*Evidence:* two boards; exact-boundary empty `200`; past-the-end empty `200`; walk equals the un-paged list; no duplicates; deterministic order; stable across two walks.
*Why not unconditional:* the **EU region was not tested**, and the flag is per provider, not per region.
*Conditions:* one EU board (`jobs.eu.lever.co`) run through the probe, **or** accept that EU boards are covered by assumption.

### Greenhouse `single_response_complete` - NO-GO
Unnecessary when `total_field_verified` is used (the classifier prefers the total check) and strictly weaker evidence.

### Ashby `single_response_complete` - NO-GO
No total, no pagination metadata, and the only way to verify completeness is an independent count. Largest board seen 807; a cap above that is not excluded.

### `empty_listing_authoritative` (all three) - NO-GO
No existing board with zero postings was observed; only *nonexistent* boards (404) were. **Consequence to be aware of:** a board whose last job closes never closes in the database. To obtain evidence, record a board's transition to zero over time.

### Ashby `id_fallback_from_url` - NO-GO (not needed)
`id` is present on 976/976 entries and equals the URL's last segment 976/976. The fallback would never run; leave it off.

### Token casing (`board_key`) - no change now
Observed: Greenhouse and Ashby case-insensitive, **Lever case-sensitive**. The current identity function (case preserved) is correct for Lever and merely creates duplicates for the other two. A future casefold would be justified for Greenhouse and Ashby **only**, never Lever.

## 8. Unresolved questions

1. Does a Greenhouse or Ashby board with more than ~1,000 postings come back complete? (no hidden cap observed up to 900 / 807)
2. Is Greenhouse `meta.total` computed independently of the list?
3. What does an **existing board with zero postings** return (`200` + empty, or something else)?
4. Is Ashby `isListed:false` ever present in the public listing? (0 of 976 seen)
5. Does an Ashby `jobUrl` resolve to a real page? (templated; not visited)
6. Lever EU region behaviour and Greenhouse EU hosting.
7. Behaviour over hours/days: churn between scans, `ETag` stability, and any rate limit under sustained or concurrent use. Stability was only compared seconds-to-a-minute apart, and nothing was observed at more than about 1 request per second (the committed script's 3-7 request bursts excepted).
8. Is the Greenhouse escaping uniform across all boards, or only the three tested? (the fix should unescape defensively)
9. Decisions D3-D5 (size cap, HTML budget, Lever description scope).
10. Only 2-3 boards per provider were sampled; large employers may not be representative of small ones.

## 9. Scope confirmation

**The validation run itself** (live requests, 13:53-14:05 UTC) changed only `scripts/validate_ats_provider_extended.py` (new)
and `docs/ats-validation/`. No production code changed.

**The pre-PR audit that followed** then changed, in `inroad-sourcing` only:
- D1 (validation scripts report what actually came back): `scripts/validate_ats_provider.py`,
  `scripts/validate_ats_provider_extended.py`, new `tests/test_validation_scripts.py`.
- D2 (Greenhouse escaped content): `app/ats/normalize.py` (`unescape_markup`), `app/ats/greenhouse.py`, tests in
  `tests/test_ats_normalize.py` and `tests/test_ats_adapters.py`.
- Honest request accounting for the probe (SafeFetcher retries 502/503/504), a guard against caching inside the repo,
  and the reproducible offline analysis: `scripts/validate_ats_provider_extended.py`, new
  `scripts/analyze_ats_validation_cache.py`, `evidence/offline-analysis.json`.
- Stronger tests: timeouts do not leak through a one-connection pool (`tests/test_job_scan_sink_durability.py`) and the
  absence step's own listing filter (`tests/test_job_ingest_db.py`).
- Documentation: this report, `README.md`, `CLAUDE.md`.

**Not changed:** `JOB_INGESTION_ENABLED` (still `false`), every provider capability flag (all `False`), the database schema
and migration (SHA unchanged), the existing company-research flow, and the four sibling repositories (0 changed paths each).
**No provider request was made during the audit** - everything was re-derived from the cached bytes and mock transports.
**Decisions D3-D6 are open** and nothing was changed for them.
