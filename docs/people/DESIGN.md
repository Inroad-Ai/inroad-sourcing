# People and contact evidence (PR #8) - design

Status: **Stages 1-5 built; Stage 5 awaiting G5 review (section 26).**
G4.5 is closed and D21 accepted. Stage 5 adds the arq job, recovery sweep,
dispatcher, settings (all off) and the `/v1/company-people` routes. A-03
does not exist, so every people route answers `503
service_auth_unavailable`; nothing collects on its own and nothing is
reachable.

This document is the contract for PR #8. Once approved, where code and this
document disagree, one of them has a bug - fix whichever is wrong, don't let
them drift. It follows `docs/signals/DESIGN.md` (PR #7): same run, lease and
fencing model, same outcome vocabulary, same evidence discipline. It never
modifies PR #7 code, tables or functions (D7).

Numbering (D12): "PR #8" is this repo's internal label. It merges as GitHub
PR #9 (PR #7 merged as #8). In `inroad-docs` it is work package **B-09
"Contacts v2"** (BC-10). "plan-D16" below means `six-month-plan.md`'s
decision D16, not one of this document's decisions.

## 0. G0 decision record

| # | Decision | Status | Where it lands |
|---|---|---|---|
| **D1** | No Apollo, Hunter or any vendor adapter in PR #8. A vendor boundary is described (section 10.1) but nothing is built, and `vendor` is not a storable provider. | **Decided (G0)** | §1, §10.1 |
| **D2** | Contact ranking, reachability, prioritization and person-to-job mapping belong to `inroad-intelligence`. Sourcing provides descriptive `function`/`seniority` labels of the published title only. The plan's B-09 wording ("ranked contacts + reachability") needs an `inroad-docs` update (follow-up FU-3). | **Decided (G0)** | §1, §5.1 |
| **D3** | No LLM extraction, and no PR #5 `LEADER` facts, as an authoritative PR #8 source. Extraction is deterministic. | **Decided (G0)** | §1, §6.2 |
| **D4** | A professional profile URL that a first-party page directly publishes for a person may be stored as plain text. It is never fetched, unfurled, validated over the network or followed (section 9). | **Decided (G0)** | §5.4, §9 |
| **D5** | The 90-day retention is **provisional, pending legal approval** (gate P1). Retention and erasure behavior is specified per data class in section 8. | **Decided (G0), values provisional** | §8 |
| **D6** | Read access has its own default-off flag **and** requires A-03 service authentication. An allow-list is not an alternative. | **Decided (G0)** | §11 |
| **D7** | Parallel people-specific modules, tables and guard functions. No refactor, rename or modification of PR #7 code, tables or functions. | **Decided (G0)** | §12, §17 |
| **D8** | Page finding uses homepage links, revalidated stored discovery and at most three safe path probes. The shared sitemap/discovery fallback is never used. | **Decided (G0)** | §6.1 |
| **D9** | PR #5 already stores leader names and titles (`structured_facts`) and team-page text (`source_documents`) with no retention. **Outside PR #8.** Proposed follow-up **FU-1** (retention, purge and suppression for PR #5 people data). **Recommended production gate P8:** FU-1 resolved before people collection is enabled in production, because suppression and erasure here are hollow while a parallel ungoverned copy exists in the same schema. | **Deferred issue + proposed gate** | §15, §16 |
| **D10** | `staff` and `board` affiliations are in scope. `advisor` is stored only with explicit first-party identification: a governing section heading naming advisors or an advisory board. A title word alone ("Financial Advisor") never makes an advisor. Investors are never stored. | **Decided (G0)** | §6.2 |
| **D11** | Erasure and opt-out intake owner. **Production gate P5:** a named owner and runbook for receiving, verifying and executing requests. Sourcing supplies the mechanism (section 8). | **Production gate** | §8, §16 |
| **D12** | Internal "PR #8", GitHub #9, plan B-09. | **Decided** | header |
| **D13** | Jurisdiction scope (e.g. whether to exclude EU/UK companies until legal review). **Production gate P1** (legal). | **Production gate** | §16 |
| **D14** | inroad-api's LinkedIn search/scraping via Olostep, and its storage of vendor emails without confidence, provenance date or retention. **Outside PR #8.** Proposed follow-up **FU-2**, to the inroad-api owner. | **Deferred issue** | §15 |
| **D15** | Schema consolidated from 15 tables to **12** (section 12). | **Decided (G0)** | §12 |
| **D16** | People tables are deletable only through hardened `SECURITY DEFINER` functions: trusted `search_path`, schema-qualified bodies, `EXECUTE` revoked from `PUBLIC` and granted per role, atomic, foreign keys enforced. The runtime role gets no `DELETE` grant. Erasure stays auditable per request (section 8.4). | **Decided (G0), refined** | §8.4, §12 |
| **D17** | Fail-closed exposure guard: people routes refuse every request unless A-03 is verified, or an explicit local-only acknowledgment is set that the settings validator refuses outside `development` (section 11.1). | **Decided (G0)** | §11.1 |
| **D18** | Suppression keying: HMAC-SHA256 with canonical length-prefixed encoding and per-purpose subkeys, under a versioned keyring held outside the database. Every retained version is checked; a missing required version fails closed. Rekeying is additive and opportunistic; retirement is checked (section 8.2). | **Decided (G0), refined** | §8.2 |
| **G0-R3** | Ambiguous or conflicting identities are rejected for the run (quarantine = not written, not merged) and never acquire contact channels (section 7, rules 4 and 11). | **Decided (G0)** | §7 |

## 1. What PR #8 is, and is not

Discover **people a company publicly presents on its own website**, and
record, as separate, evidence-backed, dated observations:

- that the domain lists a named **person** (domain-scoped identity);
- the person's **affiliation** with that domain (`staff`, `board`,
  `advisor`);
- the **role/title** the page gave them;
- any **contact channel** the page published directly for them: a
  company-domain email, or a professional profile URL.

Each observation keeps its source page, page revision, method,
observation dates and a short excerpt. Currency is computed at read time.

Not in PR #8:

- Vendor enrichment of any kind (D1).
- Any email not read verbatim on a fetched first-party page. That rules
  out pattern inference, generation, completion, de-obfuscation, SMTP or
  MX probing, and "verification".
- Fetching LinkedIn or any profile host (D4). Third-party pages.
  Search engines.
- LLM extraction and PR #5 facts (D3).
- Ranking, scoring, reachability, "best contact" and person-to-job
  mapping (D2).
- Cross-company identity, and fuzzy or nickname merging (section 7).
- Phone numbers, photos, bios, personal-domain emails.
- Any change to `inroad-api`, `inroad-web`, the research pipeline
  (including PR #5's leadership extractor), ATS code or flags, or PR #7
  code, tables, functions or behavior.

## 2. Current state (verified 2026-10-21)

### inroad-sourcing

- **Discovery already classifies people pages.**
  - `PageType` has `TEAM`, `LEADERSHIP`, `PEOPLE`, `ABOUT`, `COMPANY` and
    `CONTACT` (`app/domain/website_discovery.py:14`).
  - `app/discovery/classifier.classify` is pure, matching whole path
    segments and anchor text.
  - Priorities: TEAM/LEADERSHIP 95, PEOPLE 92, ABOUT 90.
- **PR #5 extracts people with an LLM.** `ExtractorType.LEADERSHIP`
  writes `structured_facts` rows of `FactType.LEADER` (`{"name",
  "title"}`, key `leader:<lowercased name>`). Team-page `clean_text` is
  stored in `source_documents`. Both cascade only with their research run;
  there is no retention or suppression (D9).
- **PR #7** stores a person's name as a `leadership_change` signal's
  `claim_subject`. It is not linked here.
- **Nothing in `app/` handles email, phone, LinkedIn or vendors.**
  `homepage_parser` ignores `mailto:`.
- **Reusable unchanged:**
  - `SafeFetcher`: SSRF checks at connect time on every hop;
    `allowed_hosts` pins exact https host and port 443 per hop;
    `allow_redirect` per-hop hook; streamed caps; `robots_tags`.
  - `RobotsPolicy` and `robots_directives.from_header`.
  - `app/discovery/url_normalizer`, `scope_policy`, `classifier` and
    `homepage_parser`.
  - `app/utils/domain.normalize_domain`.
  - `CompanyAliases`.
  - `classify_persist_error`, `bound_waits` and `exception_fields`.
- **Not reusable unchanged:**
  - Signal tables pin `provider` by CHECK.
  - `SignalBudget` is keyed by `SignalProvider`.
  - The PR #7 guard functions allow deletion only via
    `session_replication_role = replica`. That also disables foreign-key
    enforcement, which is unacceptable for routine retention.

  Hence D7 and D16.
- **Crawler and shared discovery are unsafe for this use.** The crawler
  treats a robots failure as allow-all and ignores meta robots and
  `X-Robots-Tag`. The discovery fallback fetches declared sitemaps
  without a Disallow check or host pin (PR #7 gate 7). Neither is used
  (D8).
- **Exposure.**
  - The container runs `uvicorn --host 0.0.0.0`, and the Dockerfile
    targets platforms like Render and Fly that inject `$PORT`.
  - No deployment config in any repo shows the service is private.
  - `Settings.env` defaults to `"development"`, so a production process
    with `ENV` unset looks like development.
  - There is no service authentication (A-03 is not built).

  Section 11.1 is designed around these facts.
- Alembic head: `0e7063f774f7`.

### inroad-api (read-only)

- Has a `people` table (user-scoped), discovery by team-page probing and
  LLM extraction, a **LinkedIn search-and-scrape fallback via Olostep**,
  and an Apollo-then-Hunter waterfall on each user's own credentials.
- No retention, deletion, opt-out or suppression; dossiers are kept
  forever in `research_runs.raw_response`.
- It does not call sourcing. These practices are D14 / FU-2, not
  changed here.

### Plan (`six-month-plan.md`)

- B-09/BC-10 covers role mapping, verification, reachability, the
  plan-D16 split and connector evaluations.
- **plan-D16:** vendor-found contacts are private to the user; only
  public-source contacts enter the shared catalog.
- §15.4: public-page contacts have a 90-day TTL.
- §18: legitimate interest, transparency, retention limits,
  export/delete, minimal data, and legal review before launch.

## 3. Privacy and identity invariants

These are the rules every stage keeps. Each gets a test in the stage that
implements it; Stage 1 tests the pure ones.

**Collection**

1. **Disabled and unreachable by default.** No people request leaves the
   process unless both collection flags are on and the job re-checks them
   at run time. No people route serves a request without A-03 or the
   local-only acknowledgment (D17), whatever the flags say.
2. **First-party only.**
   - A person is recorded only from a page on the company's current root
     site.
   - We fetch that page in this run over https, pinned to the one host
     whose robots.txt we read in this run.
   - The page must be allowed by robots.txt, meta robots and
     `X-Robots-Tag` on every hop.
3. **Domain suppression stops requests.** A suppressed domain gets no
   request at all, robots.txt included.
4. **No URL from extracted content is ever fetched** (section 9). Fetch
   targets are a distinct type built only from the fixed sources in
   section 6.1.

**Contacts**

5. **No contact we did not read.**
   - An email exists only if the exact address appeared on a fetched
     first-party page, in a `mailto:` href, visible text, or that
     person's JSON-LD.
   - Its domain must be the company's registrable domain or a subdomain
     of it.
   - It is never generated, completed, de-obfuscated, or inferred from a
     pattern.
6. **No anti-harvesting bypass.** Cloudflare email protection, `[at]` or
   `(dot)` obfuscation, image-rendered addresses and script-assembled
   addresses are refused and counted, never decoded.
7. **Nothing is verified.** The only `verification` value is
   `unverified`, enforced by the contract and by a CHECK.

**Identity and attribution**

8. **Separate concepts, separate rows.** Person (identity), affiliation,
   role and channel are distinct. A title is a dated observation of a
   role, never a property of the person. An email or profile URL is never
   an identity key and never joins two people.
9. **False negatives over wrong merges.**
   - Identity is scoped to one domain.
   - No fuzzy, nickname, initial or transliteration matching.
   - Ambiguity drops the observation and counts it (section 7).
10. **Attribution is structural.** A title, email or profile URL attaches
    to a person only from inside that person's card or JSON-LD object,
    never from nearby flat text.
11. **Nothing is permanent.** Every affiliation, role and channel carries
    `first_observed_at`/`last_observed_at`. Currency is computed at read
    time, and the default is "not current" whenever anything is unknown.
    Currency windows never exceed the retention window.

**Data minimization and privacy**

12. **Minimal data.** Only the fields in section 5.5 are stored.
13. **Suppression wins everywhere.** A suppressed person, email, profile or
    domain:
    - is dropped in memory before a batch is built;
    - is refused again inside the write transaction;
    - is filtered on read;
    - never reaches logs or validation artifacts (section 8.2).
14. **Erasure is honest.** Erasure deletes from the live database and adds
    suppression so the data cannot be re-collected. It does not claim
    removal from backups, WAL archives or consumers' copies (section 8.5).
15. **Safe logging.** Logs carry counts, codes, hosts and ids, never names,
    titles, emails, profile URLs, page paths, excerpts or exception text.
    A log-capture test enforces this.

**Persistence and outcomes**

16. **Order-safe, fenced persistence.** This is the PR #7 model: a lease
    epoch per `(domain, provider)`, and `observed_at` clamped to the
    database clock. Late observations widen windows but never reverse
    newer state.
17. **Absence of people is not evidence of no people.** Outcomes separate
    "looked and found none" from "could not look".

## 4. Concepts

```
person      (identity: one name as listed by one domain)
 └─ affiliation  (person ↔ domain, kind = staff | board | advisor)
     └─ role     (title as published + function/seniority labels)
 └─ channel      (email | profile_link, published for this person)
company channel  (role inbox such as press@, belongs to the domain)
evidence ──► (affiliation | role | channel) @ page revision
absence  ──► (person, page revision)  - "complete revision did not list them"
```

- **Person.** `(domain, name_key)` and a display name. No title, contact
  or affiliation kind on it. It exists separately from affiliation because
  one person can hold two affiliations on one domain (a CEO who is also on
  the board). It is also the anchor for erasure.
- **Affiliation.** "This domain lists this person as `kind`." An
  observation window and evidence. Listing status is derived (section 7A),
  never stored as "departed".
- **Role.** "This page, at this time, gave this affiliation this title."
  Several may exist. "Current" is computed at read time.
- **Channel.** A published email or profile URL for a person, or a
  company role inbox. It has an observation window, an origin and
  `unverified`.

## 5. Data contracts

Domain types live in `app/domain/people*.py`: pure dataclasses and enums
in the `app/domain/signals.py` style, with no SQLAlchemy, httpx, Pydantic
or Redis. Lengths are domain constants, mirrored later by CHECKs.

### 5.1 Enums

| Enum | Values |
|---|---|
| `PeopleProvider` | `first_party` |
| `AffiliationKind` | `staff`, `board`, `advisor` |
| `ChannelKind` | `email`, `profile_link` |
| `ChannelSubject` | `person`, `company` |
| `ChannelOrigin` | `page_mailto`, `page_text`, `page_jsonld`, `page_link` |
| `Verification` | `unverified` |
| `ExtractionMethod` | `jsonld_person`, `microdata_person`, `repeated_card` |
| `ProfileHost` | `linkedin.com`, `github.com`, `x.com`, `twitter.com` (closed allow-list) |
| `RoleFunction` | `executive`, `engineering`, `product`, `design`, `data`, `security`, `sales`, `marketing`, `customer`, `people`, `recruiting`, `finance`, `legal`, `operations`, `other`, `unknown` |
| `RoleSeniority` | `founder`, `c_level`, `vp`, `head_or_director`, `manager`, `individual`, `unknown` |
| `SuppressionKind` | `domain`, `person`, `person_any_domain`, `email`, `profile` |
| `SuppressionOrigin` | `opt_out`, `erasure_request`, `domain_opt_out` |
| `ListingStatus` (derived only) | `listed`, `no_longer_listed`, `unknown` |
| `Currency` (derived only) | `current`, `stale`, `superseded`, `no_longer_listed` |

The function and seniority labels (D2) come from a deterministic,
versioned lexicon (`TITLE_LEXICON_VERSION`) over the title words. They
describe the text; they are not a judgment.

- Seniority uses a fixed precedence when a title has several terms
  ("Co-founder & CTO" gives `founder`); the precedence is part of the
  lexicon.
- Unknown words give `unknown`, never a guess.
- No label, ordering or score is computed across people.

### 5.2 Keys and normalization

- `normalize_name`:
  1. NFKC.
  2. Remove parenthesized and bracketed content (which drops "(née
     Smith)" and "(she/her)" by design).
  3. Collapse whitespace.
  4. Strip leading honorifics (`Dr`, `Mr`, `Mrs`, `Ms`, `Mx`, `Prof`) and
     trailing post-nominals and generational suffixes (`PhD`, `MBA`,
     `CPA`, `MD`, `Jr`, `Sr`, `II`, `III`), with or without trailing
     dots or commas.
  5. Casefold.

  For the key only, also strip combining marks (NFKD). The display name
  keeps diacritics and casing as published, after steps 1-4.
- `name_key = sha256("name:v1:" + key_form)` as 64 hex characters (full
  digest; no truncation).
- `title_key = sha256("title:v1:" + normalize_title(title))`, where
  `normalize_title` applies NFKC, casefolds, collapses whitespace and
  treats `&`/`and` and `,`/`-` as equivalent.
- `email value_key` is the address lowercased in full, after IDNA-encoding
  its domain.
- `profile value_key` is `https://<host without www>/<path without
  trailing slash>`, with no query or fragment. The path shape must match
  the host's profile pattern:
  - `linkedin.com/in/<slug>`;
  - `github.com/<user>`;
  - `x.com/<handle>` or `twitter.com/<handle>`.

  Anything else is dropped.
- `page key` is `(domain, normalized_url)`. `revision_hash` is the sha256
  of the canonical serialization of the page's extracted people payload
  (sorted names, titles, kinds and channels), not the raw bytes.
- `domain` is `normalize_domain(...)`. There is no companies table.

### 5.3 Acceptance

- **Name.** All of:
  - 2-5 tokens, 3-80 chars;
  - ≥ 2 tokens beginning with a letter;
  - no digit, `@`, `/` or `:`;
  - not a company alias;
  - not a section heading or stoplisted phrase ("Our Team", "Leadership",
    "Board of Directors", "Meet the Team", "Advisors", "Investors");
  - not all-caps longer than 3 tokens.
- **Title.** 2-200 chars, < 12 tokens, not itself an acceptable name, and
  not a sentence (no internal sentence-ending period).
- Rejected items are counted (`names_rejected`, `titles_rejected`).

### 5.4 Channels

- **Email (person).** Inside the person's card or JSON-LD, the address
  domain is the company domain or a subdomain of it, and the local part is
  not a role inbox. Otherwise:
  - A role-inbox local part (`info`, `hello`, `press`, `media`, `pr`,
    `careers`, `jobs`, `recruiting`, `talent`, `hr`, `support`, `sales`,
    `contact`, `team`, `admin`, `privacy`, `legal`, `security`,
    `investors`, `ir`, `partners`, `office`, `noreply`, `no-reply`) gives
    a **company channel** (`subject=company`).
  - A non-company domain is refused (`channels_refused_personal_domain`).
  - The same address in two people's cards on one page is attached to
    neither (`channels_shared`).
- **Profile link (person).** An `<a href>` or JSON-LD `sameAs` inside the
  person's card or object, on the `ProfileHost` allow-list, in a profile
  path shape. It is stored as text (section 9).
- At most 3 distinct channels per person; more means none are attached
  (section 7, rule 9). Phone numbers are never stored.

### 5.5 What is stored

| Row | Stored | Never stored |
|---|---|---|
| person | domain, name_key, display name (≤ 120) | bio, photo, pronouns, former names, location, education |
| affiliation | kind, observation window | department, tenure, start/end dates |
| role | title as published (≤ 200), title_key, function, seniority, lexicon version, window | description |
| channel | subject, kind, value (≤ 254 / ≤ 300), value_key, origin, `unverified`, window | anything not on a fetched page |
| evidence | target, page revision, method, extractor version, ≤ 300-char excerpt (nullable), sha256 | page body |
| page / revision | URL, revision hash, window, `complete`, directives seen | HTML, clean text |

## 6. Source discovery and extraction

### 6.1 Finding pages and revalidating reused records (D8)

**Establishing the current site, every run, before anything else:**

1. If the domain is suppressed, stop: no request is made (invariant 3).
2. Fetch `https://<domain>/` with `allowed_hosts = {domain, www.domain}`
   and https only. A redirect to any other host is `redirect_rejected`, and
   nothing more is fetched. The landed host `H` is the **current site** for
   this run. An http-only site is refused.
3. Fetch `https://H/robots.txt` under RFC 9309: 4xx means no
   restrictions; 5xx, 429 or a network failure means `robots_unavailable`,
   and the run stops.
4. From here on every fetch uses `allowed_hosts = {H}`, the SSRF checks
   in `SafeFetcher` (unchanged, every hop), and `allow_redirect` that
   accepts a hop only if it is on `H` and robots-allowed. A same-site link
   on the other www variant is rewritten to `H`.

**Candidate sources, in order, until the page cap:**

| # | Source | What is reused | What is trusted | Revalidation |
|---|---|---|---|---|
| 1 | `people_pages` registry (pages that yielded people before) | normalized URL only | nothing | full candidate revalidation (below) |
| 2 | Links on the homepage fetched **this run**, classified by `classify()` as LEADERSHIP/TEAM/PEOPLE/ABOUT/COMPANY; plus the same from at most one ABOUT/COMPANY page (one hop) | URL + anchor text from this run | nothing | full candidate revalidation |
| 3 | `research_runs.discovery_result` for the same domain: ≤ 7 days old, `schema_version` matches, `from_dict` parses | candidate URLs only; their stored `page_type` is ignored and URLs are re-classified now | nothing - not the stored root, scope, robots, status, title or DNS | whole record discarded unless `site_key(stored root host) == site_key(H)`; then full candidate revalidation per URL |
| 4 | Probes: `/team`, `/about`, `/leadership` (constants, at most 3) | - | - | full candidate revalidation |

**Full candidate revalidation** (pure, `app/people/scope.py`, Stage 1). A
URL becomes a `FetchTarget` only if all of these hold:

1. It re-normalizes with `app/discovery/url_normalizer`.
2. Scheme `https`, or `http` rewritten to https for the same site.
3. No userinfo; port absent or 443.
4. Host equals `H` after www-variant mapping. The scope policy's
   `ROOT_SITE` only; subdomains are never fetched.
5. No query string and no fragment.
6. Path depth ≤ 4, no file extension outside `{"", .html, .htm, .php,
   .aspx}`, and not a pagination, tag, author, login, search or feed path.
7. It is allowed by **this run's** robots.txt for `InroadSourcingBot`.
8. It is not already a target (dedupe by normalized URL).

At fetch time, `SafeFetcher` independently re-checks the URL shape,
`allowed_hosts`, DNS/IP SSRF on connect, and the per-hop `allow_redirect`.
No stored DNS result, robots decision or HTTP status is ever reused.

**Not reused:** `source_documents` text and crawl results (different
robots semantics, no directive checks), PR #7 `signal_sources` (another
feature's table), PR #5 facts (D3), and sitemaps of any kind.

**Page directives.** A page whose meta robots or `X-Robots-Tag` (ours or
untargeted) carries `noindex`, `noarchive`, `nosnippet` or `none` is
skipped entirely. With `nofollow`, the page is read but none of its links
are followed.

**Out of scope:** subdomains, third-party hosts, JS-rendered pages (we see
no people: `succeeded` with zero accepted), http-only sites.

### 6.2 Extraction (pure, `app/people/`, Stage 3)

Methods, recorded on evidence:

1. **JSON-LD `Person`.**
   - Accepted forms: a standalone `Person`, or `Organization.founder` /
     `.employee` arrays, giving `staff`.
   - Reads `name`, `jobTitle`, `email` and `sameAs`.
   - `worksFor`/`affiliation`, if present, must match a company alias.
   - `Organization.member` gives `advisor`/`board` only under the
     section rule below; otherwise it is skipped.
   - Article `author`, `creator` and `publisher` nodes are never
     candidates.
   - `image` and `url` are ignored.
2. **Microdata/RDFa `schema.org/Person`.** Same fields and rules.
3. **Repeated cards.**
   - Requires ≥ 2 sibling elements with the same tag and class signature.
   - Each card has one acceptable name and at most one title. The title
     is the element with a `title|role|position|job` class, otherwise the
     first short text after the name.
   - A lone block never qualifies.

**Affiliation kind (D10).** The nearest governing heading of the card set,
or the JSON-LD context, decides it:

- "board", "board of directors", "board members", "our board" give `board`.
- "advisors", "advisory board", "advisory council" give `advisor`.
- Otherwise `staff`.

A title alone never sets `board` or `advisor`.

**Excluded regions and sections:**

- `<blockquote>`, `<figure>`, `<nav>`, `<header>`, `<footer>`, `<aside>`
  and comment blocks.
- Elements whose class or id contains `testimonial|quote|review|
  customer|client|logo|author|byline|speaker|event`.
- Card sets under headings matching "investors", "backed by", "customers",
  "clients", "partners", "testimonials", "speakers" or "what people say".

Every accepted candidate needs a ≤ 300-char excerpt from its own card or
object that contains the name. A revision is `complete` only if the page
was untruncated, ≥ 1 card set or JSON-LD people list was found, and no
extraction limit was hit. `PEOPLE_EXTRACTOR_VERSION` is bumped on any rule
change, with negative tests. All fixtures use invented people.

## 7. Identity resolution and deduplication (false negatives first)

Resolution is a pure function, `resolve_people(candidates, *, domain) ->
(resolved, counters)` (Stage 1 contract, Stage 3 inputs).

1. **Scope.** Identity is `(domain, name_key)`. Two different domains
   never share a person, whatever the evidence: the same name, email or
   profile URL. There is no cross-domain lookup in collection, persistence
   or reads.
2. **Common names, same page.** The same `name_key` twice on one page,
   in the **same affiliation kind**, with different `title_key`s is two
   people we cannot tell apart. **Every** observation of that name in the
   run is dropped (`same_page_title_conflict`). The same name and title
   twice merges. The same name under two kinds on one page (a CEO card in
   the staff grid and a "Chair" card under "Board of Directors") is the
   common founder-on-the-board layout. It gives two affiliations (rule 5),
   and the kinds' titles are never compared with each other.
3. **Common names, same run, different pages.** The same `name_key` on
   two pages with titles whose `function` labels differ (both known) and
   whose `title_key`s differ: treat as ambiguous and drop every
   observation of that key in this run. Same function, or one title
   missing or `unknown`: merge ("CEO" on /leadership and "Co-founder &
   CEO" on /about).
4. **Across runs (G0 refinement 3).** An existing `(domain, name_key)` is
   compared with the stored state before anything is attached.
   - **Accepted as a new role row:** the new title's known `function`
     equals that of every role of the same affiliation that is still
     current (observed within 90 d), or no such current role exists. The
     old row is never rewritten; it becomes `superseded` at read time.
   - **Quarantined:** a different known `function` while a conflicting
     role is still current. "Engineer" stored and current, "Sales
     Director" observed now, might be two people. The whole observation
     for that name in this run (affiliation sighting, roles, channels) is
     rejected and counted as `identity_conflict_existing`.

     It stays rejected until the old role ages out of currency or the
     person becomes `no_longer_listed`. A genuine role change is therefore
     accepted late, never merged early.
   - **Quarantined:** any person channel whose `value_key` is already
     attached to a *different* person on the same domain
     (`channel_owned_by_other`). The **whole name** is rejected for the
     run, not just that channel (rule 11). A channel never moves.
   - **Residual risk:** two same-name people in the *same* function,
     listed in different runs, can still collapse into one person. It is
     visible as multiple role rows, and accepted.
5. **Multiple roles.**
   - One person can hold `staff` and `board` affiliations; each has its
     own roles.
   - A combined title ("Co-founder & CTO") is one role row with one
     function and one seniority by lexicon precedence. It is not split.
6. **Name changes.** A new published name is a new `name_key`, so a new
   person. The old person stops being listed and ages out by retention.
   Former names are never stored (parenthetical content is removed), and
   the two are never linked.
7. **People moving between companies.** They appear as a new person at
   the new domain, and the old domain's person ages out. A shared profile
   URL or email across domains is neither looked up nor recorded as a
   link. A future reversible `person_identity_links` table would need its
   own design and approval, and is not proposed.
8. **Variants.** "Jon"/"Jonathan", "J. Smith", transliterations and
   reordered names ("Smith, Jane") are distinct keys and are never
   merged. A comma inside a name rejects it.
9. **Channels are not identity.** An email or profile URL that appears
   under two different names **anywhere in the run** is attached to
   neither. This includes a name that was itself rejected: an address shared
   with an ambiguous card is not safely anyone's. A person whose cards
   carry more than 3 distinct channels gets **none** (a misread card is
   likelier than a person with four addresses). A channel never moves
   between people.
10. **No links to PR #7 signals or PR #5 facts.**
11. **Ambiguous identities never acquire channels (G0 refinement 3).**
    - Every rule above that finds ambiguity (2, 3, 4) **rejects** the whole
      name for the run: affiliations, roles and channels alike. There is
      no partial acceptance, and the channel is never attached to "one of
      them".
    - The resolver returns only `(name_key, reason)` for rejected names,
      with no names, titles or channel values. Those feed counters and are
      never persisted in v1.
    - "Quarantine" means *not written and not merged*. A rejected name is
      re-evaluated from scratch on the next run. There is no
      partially-trusted state.

## 7A. Listing status and currency (derived at read time, never stored)

**Listing status.** This is computed per person from evidence sightings
and absences. No status column and no transition table exist.

For each page that ever listed the person, the page **still lists** them
unless **two** absences hold, where each absence comes from a revision
that:

- is `complete`;
- was observed after the person's last sighting on that page;
- is at least 24 h apart from the other.

Then:

- The person is `listed` if any such page still lists them.
- They are `no_longer_listed` if every such page has the two absences.
- They are `unknown` if there is no sighting at all. A sighting from an
  incomplete revision still counts as a sighting; only *absences* need
  complete revisions.

**Never counted as an absence:**

- incomplete revisions;
- failed fetches, robots denial, budget exhaustion;
- a page that disappeared: a person on a vanished page simply ages out by
  retention.

A later sighting automatically makes the person `listed` again. Order is
irrelevant: the result depends only on observation times, so a late or
replayed delivery cannot flip it wrongly. This is the PR #6/PR #7
dual-absence idea without stored state.

**Currency** (`assess_people_currency`) always comes with raw dates and a
`blockers` list.

| Object | `current` only if | Otherwise |
|---|---|---|
| affiliation | person `listed` and affiliation `last_observed_at` ≤ 90 d ago | `no_longer_listed` or `stale` |
| role | affiliation current, and the role is the most recently observed for that affiliation (exact ties: both, flagged `title_conflict`) | `superseded` or `stale` |
| channel | person-subject: person `listed` and `last_observed_at` ≤ 60 d; company-subject: ≤ 60 d | `stale` |

The read contract says "observed", never "is". A team page can be months
out of date on the day we read it.

## 8. Privacy, suppression, retention and erasure

**Not legal advice.** These are engineering controls. Lawful basis
(legitimate-interest assessment, DPIA if required), notices, periods and
jurisdiction are gate P1.

### 8.1 Data classes

| Class | Contents | Personal data? |
|---|---|---|
| A - identity and observations | `persons`, `person_affiliations`, `person_roles`, person `contact_channels` | yes |
| B - evidence | `people_evidence` excerpts (contain name, often title) | yes |
| C - page records | `people_pages` URLs and `people_page_revisions` (a URL can name a person, e.g. `/team/jane-doe`); `person_listing_absences` (link a person to a page) | yes, by linkage |
| D - company channels | role inboxes | generally not, but retained on the same clock |
| E - operational | `people_runs`, `people_collection_states`, `people_provider_attempts` (domain, counts, codes, company aliases) | no - a test asserts no person field enters summaries or stats |
| F - suppression ledger | `people_suppressions` (HMACs, origin, request reference) | pseudonymous personal data |
| G - outside the database | backups/WAL/PITR archives, replicas, validation `--review-out` files, consumer copies of read responses, Redis job payloads (run id only), logs (no personal data by invariant 15) | varies |

### 8.2 Suppression (D18)

**Keys:**

| Kind | Purpose fields (canonically encoded, below) | Effect |
|---|---|---|
| `domain` | stored **plaintext**: `normalize_domain(domain)` (a company, not a person) | no requests for the domain; existing rows are purged |
| `person` | `(domain, name_key)` | that person on that domain |
| `person_any_domain` | `(name key form)` | the name on every domain; offered only on explicit request; over-suppresses namesakes (a safe-direction coverage loss) |
| `email` | `(email value_key)` | that address, person or company channel |
| `profile` | `(profile value_key)` | that profile URL |

**Canonical encoding (G0 refinement 1).** No string concatenation with
separators that could appear in the data.

- The HMAC message is the ASCII label `inroad.people.suppression`, then a
  1-byte format version (`0x01`), then the purpose label, then each field
  as UTF-8.
- The purpose label is one of `person`, `person_any_domain`, `email`,
  `profile`.
- The purpose label and every field are **length-prefixed** (4-byte
  big-endian length, then the bytes). So `("ab", "c")` and `("a", "bc")`
  can never encode the same message.
- Fields must already be in their normalized key forms (section 5.2).
  Encoding re-checks that each field is non-empty, NFC-stable and free of
  control characters. It **raises** rather than silently normalizing,
  because a second, divergent normalization is how a suppression stops
  matching.

**Purpose separation, two independent layers:**

1. The purpose label is part of every message.
2. Each purpose uses its own subkey,
   `HMAC(master_v, "inroad.people.suppression.subkey" ‖ len ‖ purpose)`.

An email that equals some name key form therefore cannot match a `person`
suppression, and a leaked subkey for one purpose does not help forge
another. `domain` is plaintext and compared only against `domain` rows.

**Algorithm.** HMAC-SHA256, keeping the full 32 bytes. A plain hash is not
enough: names and emails are low-entropy, and anyone with database read
access could test candidates offline.

**Keyring (G0 refinement 1).**

- `PEOPLE_SUPPRESSION_KEYS` holds versioned entries, each
  `<version>:<status>:<base64 key>`.
  - `version` is a positive integer.
  - `status` is `active` or `verify`.
  - The key is ≥ 32 bytes.
- The keyring lives in the platform secret store, never in the database,
  logs or repo. Every ledger row stores its `key_version`.
- **Parse is strict and fails closed.** Any of these refuses the keyring:
  - a malformed entry, a duplicate version or a short key;
  - zero or more than one `active` version;
  - an `active` version lower than a `verify` version (a rollback).

**Matching.**

- A candidate is checked under **every** version in the keyring.
- Writing a new suppression uses the `active` version only.
- **Fail closed on missing keys.** The persistence layer (Stage 2) passes
  the set of `key_version`s present in the ledger. If any is absent from
  the keyring, the keyring is refused with `suppression_unavailable`:
  collection fails before any request, reads return `503`. A suppression
  under a version we cannot compute is never silently ignored.

**Rotation:**

1. Add the new version as `active` and demote the old one to `verify`.
2. Nothing is re-keyed at rotation time: the ledger holds no plaintext.

**Rekeying (opportunistic, additive).**

- Every ledger row carries a `subject_id`, a UUID shared by all rows that
  suppress the same subject.
- When a subject's plaintext legitimately reappears, the layer writes the
  same `subject_id` under the active version. It never updates or deletes
  the old row. The plaintext reappears when:
  - a collected candidate matches an old-version row (it is dropped
    anyway, and its plaintext is in memory at that moment); or
  - a new erasure or opt-out request names the same subject.

**Retirement.**

- A version may be removed from the keyring only when **every**
  `subject_id` with a row under it also has a row under a newer version.
  Stage 2 provides that check as a read-only query; Stage 1 specifies it as
  a pure function over `(subject_id, version)` pairs.
- Removing it earlier fails closed by the rule above, rather than letting
  those subjects become collectable again.
- Retired key material is destroyed only after the ledger check passes and
  every backup that still holds old-version-only rows has expired (gate
  P9).

**Key compromise.** Rotate immediately. The compromised version stays
`verify`, because it is still needed for matching, until retirement is
possible. Exposure is limited to offline guessing against existing ledger
rows. HMAC is pseudonymization, not anonymization; ledger rows are personal
data and are protected as such.

**Collisions.** A 256-bit HMAC collision is negligible. Any collision, and
any normalization collision such as two spellings sharing a key form,
only **over**-suppresses, which is the safe direction. Nothing is ever
unsuppressed by a collision.

**Where suppression is enforced:**

1. **API intake.** `POST` for a suppressed domain gives `409
   domain_suppressed`. This is a courtesy check.
2. **Job start.** The domain check runs before any request (invariant 3).
3. **In memory, after extraction and before the batch is built.** The
   provider computes the HMACs of every candidate's person, email and
   profile keys and looks them up in one query (`key_hmac = ANY(...)`).
   Matches are dropped and counted (`suppressed`); their values never
   enter the batch, the run summary, logs or validation output.
4. **In the write transaction (authoritative).**
   - `apply_people_batch` takes `pg_advisory_xact_lock_shared(<people
     suppression lock id>)` and re-checks every key.
   - Erasure and suppression inserts take the same lock exclusively.
   - So either the suppression commits first and the batch sees it, or
     the batch commits first and the erasure deletes its rows. A batch
     can never re-insert erased data after the erasure commits.
5. **On read.** Every returned person, email and profile is HMAC-checked
   and filtered. This is defense in depth against any path that bypassed
   point 4.
6. **Validation artifacts.** `validate_people_provider.py` runs the
   in-memory check (point 3) before writing anything to `--review-out`,
   and refuses to start without the keyring.
7. **Logs.** No personal values are ever logged (invariant 15).
   Suppression appears only as a count.

**After erasure** the suppression rows stay for as long as the objection
stands. Suppression is the mechanism that honors "don't collect me again";
whether the indefinite period is lawful is part of gate P1. A re-collection
of the same page re-extracts the person and drops them at point 3, then
again at point 4. The data cannot come back through collection.

### 8.3 Retention (D5 - provisional pending P1)

Retention runs daily (`purge_people`, section 8.4). It is driven by
`last_observed_at`, which is the observation clock, never write time. Each
purge removes the listed row and every row that depends on it.

| Data | Retained until | Then |
|---|---|---|
| affiliation | 90 d after its `last_observed_at` | deleted with its roles and their evidence |
| role | 90 d after its `last_observed_at` (even if the person is still listed) | deleted with its evidence |
| channel (person or company) | 90 d after its `last_observed_at` | deleted with its evidence |
| person | when it has no affiliation and no channel left | deleted with its absences |
| evidence | until its target goes, or until the revision it cites is past 90 d - whichever is first (a live target always has evidence on a fresher revision) | deleted |
| listing absence | 90 d after `observed_at`, or with its person | deleted |
| page revision | when no evidence or absence references it and its window ended > 90 d ago | deleted |
| page | when it has no revisions | deleted |
| runs, attempts, collection states | 1 year (class E, no personal data) | deleted |
| suppression ledger | while the objection stands (P1 decides the bound) | - |
| validation `--review-out` | 30 d, deleted by the operator (procedural; checked at gate P3) | - |

**Currency never outlives retention.**

- An affiliation or role is `current` only within **90 d** of
  `last_observed_at`.
- A channel is `current` only within **60 d**.
- Because the purge runs daily, a row is at most about 91 d old when
  removed.

**Derived data.** No derived table exists in sourcing; labels are columns
of the role row and go with it. Consumers' copies are class G (section
8.5).

### 8.4 Deletion mechanism and database roles (D16)

PR #7 tables can only be purged with `session_replication_role = replica`,
which also disables foreign-key enforcement. Unacceptable for a daily job.
People tables instead use:

- **New, people-specific guard functions** (D7: PR #7's are not touched):
  - `sourcing.people_row_guard()` fixes identity columns and lets
    observation windows only widen.
  - `sourcing.people_truncate_guard()` refuses TRUNCATE.
  - The guard refuses `DELETE` unless `current_user` is the table owner.
- **Two `SECURITY DEFINER` functions**, owned by the owner role:
  - `sourcing.people_purge()` applies section 8.3.
  - `sourcing.people_erase(...)` erases matching persons.

  Inside them `current_user` is the owner, so the guard allows their
  deletes. Hardening (G0 refinement 2):
  - **Trusted search path.** Each function is declared `SET search_path
    = pg_catalog, pg_temp`. `pg_temp` is listed last explicitly, so a
    caller's temporary objects can never shadow anything.
  - **Explicit schema qualification.** Every table, function and
    operator-relevant call inside the bodies is written `sourcing.<name>`
    or `pg_catalog.<name>`. A Stage 2 test parses the function source and
    fails on any unqualified relation.
  - **Restricted EXECUTE.**
    - Both functions run `REVOKE ALL ... FROM PUBLIC` in the same
      migration that creates them.
    - `EXECUTE` goes only to `people_retention` (purge) and
      `people_privacy_operator` (erase).
    - The runtime role never gets either. Tested: the runtime role, and a
      role with no grants, get `permission denied`.
  - **No caller-supplied clock.** `people_purge()` takes no `now`
    argument; it uses `pg_catalog.clock_timestamp()`. A caller cannot pass
    a future time to purge everything.
  - **Atomic.** Each call is one statement in the caller's transaction,
    and the function never commits. Any error, including a missing
    required key pair (below), raises and rolls back everything: deletes,
    suppression rows and the audit row. Tested by injecting a failure
    after the first delete.
  - **Foreign keys stay enforced.** No `session_replication_role` and no
    trigger disabling. Deletes run child-first, in the documented order,
    and an FK violation aborts the call.
- **Grants (production gate P2):**
  - The runtime role gets `SELECT, INSERT, UPDATE` on people tables, no
    `DELETE`, no `TRUNCATE`, and no `EXECUTE` on either function.
  - A separate `people_retention` role gets `EXECUTE` on `people_purge`
    only.
  - A `people_privacy_operator` role gets `EXECUTE` on `people_erase`
    only.
  - Migrations use the owner role.

  A compromised runtime credential can therefore neither delete nor
  unguard history, and the operator roles can only run the two fixed
  procedures. Until P2, one credential owns everything and these are
  bug guards only, the same caveat as PR #7.
- **Erasure (`people_erase`), one call, one transaction, under the
  exclusive suppression lock.** The database never holds the HMAC key, so
  erasure is two calls from `scripts/erase_person.py`, run as
  `people_privacy_operator`.
  1. **`sourcing.people_erase_preview(identifiers)`** (definer, same
     hardening, read-only). It returns the plaintext key forms of every
     matched person and of their derived identifiers: `person` key,
     emails, profiles. The script computes their HMACs with the active
     key.
  2. **`sourcing.people_erase(request_ref, pairs)`.**
     - `pairs` is a list of `(kind, plaintext key form, hmac,
       key_version, subject_id)`.
     - Inside the transaction the function re-matches from the
       plaintexts and recomputes the derived identifier set.
     - If any derived identifier has no supplied pair (for example, a
       channel added between preview and erase), it raises and nothing
       happens. The script re-previews.
     - Otherwise it does the following, atomically:
       - deletes affiliations, roles, channels, evidence and absences
         child-first, then the persons, then page revisions and pages
         left unreferenced;
       - inserts the suppression rows (HMAC only; plaintexts are
         discarded and never stored);
       - inserts one erasure-request audit row (below).
- **Request-level auditability (G0 refinement 2).** Erasure metadata
  shares `people_suppressions` (D15), but requests stay individually
  auditable through a `record_type` column:
  - **`erasure_request` rows**, one per call:
    - `request_id` (UUID, unique);
    - `request_ref`, the operator's ticket reference, validated to
      `[A-Za-z0-9._:-]{1,64}` so it cannot carry a name or email;
    - `executed_at` (DB clock), `executed_by` (`session_user`), and
      per-class delete counts;
    - the number of suppression rows added.
    - Kind, HMAC and version are NULL (CHECK).
  - **`suppression` rows:** kind, HMAC, version and `subject_id` are set.
    `request_id` is a self-referencing FK to the erasure-request row that
    created them, or NULL for a plain opt-out (CHECK on origin).
  - A request that matched nobody still writes its audit row, with zero
    counts, so "we ran it and found nothing" is provable.
  - Both row types are append-only under the history guard.
- **Domain opt-out.** A `domain` suppression plus erasure of every person
  and company channel for the domain.

### 8.5 What erasure does not do (no hard-deletion claim)

Erasure removes the data from the **live primary database and its
streaming replicas**. Copies remain in other places:

- **Postgres storage.** Deleted tuples stay in data files until VACUUM
  and page reuse.
- **Backups and archives.** Base backups, WAL/PITR archives and
  platform snapshots keep the data until they expire under the
  platform's backup retention. Gate P9 documents that retention.
- **Consumers' copies.** Callers of the read API keep what they already
  read. Gate P7 requires any consumer to honor erasure: a bounded cache
  TTL, or a future erasure notification (not designed here).
- **Validation `--review-out` files** on an operator's machine. These are
  procedural.

**Restore rule (gate P9).** The suppression ledger lives in the same
database, so restoring an older backup would also roll back newer
suppressions. Each erasure therefore also appends its HMAC ledger entry to
an **out-of-band, append-only store**. Before people collection or reads
are re-enabled after any restore:

1. the ledger is replayed;
2. `people_erase` is re-run for every replayed entry.

The documented guarantee is: "erased from live systems at once; residual
copies expire with backups; restores replay erasure before service
resumes". It is never "permanently deleted everywhere".

## 9. Profile URLs cannot become a fetch path (D4)

- **Type separation.**
  - `SafeFetcher` is called by the people provider only with a
    `FetchTarget`, a distinct domain type that only
    `app/people/scope.revalidate()` constructs, from the four sources in
    section 6.1.
  - Extraction outputs (`ChannelCandidate`, `PersonCandidate`) are other
    types with no conversion to `FetchTarget`.
  - Link following uses only homepage and ABOUT/COMPANY anchors that pass
    revalidation; anchors inside person cards are read as channel
    candidates, never as navigation.
- **Host pinning.** Every fetch has `allowed_hosts = {H}`. A profile host
  is never `H`, so even a bug that passed one to `fetch` fails
  `UNSAFE_URL` before DNS. A first-party page redirecting to a profile
  host fails `redirect_rejected` on the hop check.
- **No network validation.** Profile URLs are validated syntactically
  only. There is no HEAD request, unfurl, favicon or preview fetch, and
  JSON-LD `image`/`url` are ignored.
- **Tests:**
  - Stage 1: a property test feeding every extracted channel shape into
    `revalidate()` gets a rejection every time.
  - Stage 1: an import-boundary test shows `app/people/` and
    `app/domain/people*` import no network library.
  - Stage 4: a mock site whose cards link to `linkedin.com`, `github.com`
    and an attacker host registered in the mock transport records **zero**
    requests to any of them.
  - Stage 4: a static test that the provider module's only `fetch` call
    site takes a `FetchTarget`.
- **Downstream.** The read API returns the URL as a string. A human
  clicking it in inroad-web is that person's action, not a service fetch.
  Any consumer that would fetch it is a policy violation for that
  consumer's owner (gate P7).

## 10. Provider boundaries and failure semantics

### 10.1 Providers

- **`first_party`**: the only provider (section 6). $0 vendor cost.
- **Vendor (D1)**: not built, not storable.
  - Future shape, recorded only: a stateless anti-corruption adapter
    called with an A-03 broker token scoped to one user and purpose.
    It returns vendor confidence and the vendor's own guessed/verified
    status, and **persists nothing in `sourcing`** (plan-D16, §15.1).
  - Needs its own design, a vendor-terms review and A-03.

### 10.2 Outcomes

Provider outcomes are `disabled`, `skipped` (`recently_collected`,
`collection_in_progress`), `no_sources`, `succeeded`, `partial` and
`failed`, with the PR #7 §12 requirements.

- `no_sources` means no candidate page passed revalidation.
- `succeeded` with zero people means pages were read and nobody
  qualified. It is distinct from `no_sources`.

Run `collection_status` and run error codes follow PR #7's verdict rules,
re-implemented in people modules (D7). Additional run error codes are
`domain_suppressed` and `suppression_unavailable`.

`PeopleFailureCode` is a closed set:

- network and fetch: `unsafe_url`, `redirect_rejected`,
  `response_too_large`, `unsupported_content`, `timeout`,
  `network_error`, `not_found`, `rate_limited` (the site's 429),
  `provider_unavailable`, `unexpected_status`;
- robots: `robots_disallowed`, `robots_unavailable`;
- content and limits: `malformed_content`, `budget_exhausted`,
  `deadline_exceeded`, `item_limit_reached`;
- run and persistence: `identity_unavailable` (no usable homepage),
  `suppression_unavailable`, `persist_failed`, `unexpected_error`.

Every `DiscoveryFailureReason` and HTTP status maps deterministically, and
the mapping is tested exhaustively.

Stats counters:

- pages: `pages_found`, `pages_rejected_scope`, `pages_read`,
  `pages_skipped_by_directive`;
- people: `people_candidates`, `people_accepted`, `names_rejected`,
  `titles_rejected`, `ambiguous_identity`;
- channels: `channels_accepted`, `channels_refused_protected`,
  `channels_refused_personal_domain`, `channels_shared`;
- run: `suppressed`, `requests_made`, `limits_hit`.

A failed collection never ages, removes or alters anything; it records the
attempt only.

## 11. API and worker contracts (Stage 5)

### 11.1 Exposure: flags are not the control (D17)

Assume the service **may be publicly reachable**. Nothing in the
repositories proves otherwise (section 2). Controls, layered:

1. **Routes refuse without authentication, regardless of flags.** Every
   people route depends on `require_service_caller` for its scope. It
   accepts only an A-03 service token verified against the public keys in
   `SERVICE_AUTH_TRUSTED_ISSUERS` (`app/core/service_auth_keys.py`). With
   no keys configured it returns `503 service_auth_unavailable` for every
   request. There is **no unauthenticated exception of any kind**: the
   `PEOPLE_ALLOW_UNAUTHENTICATED_LOCAL` bypass this section once
   described was never built (D22, section 26), and no setting, `ENV`
   value, peer address or header admits a request without a verified
   token. Tests authenticate through FastAPI dependency overrides, which
   no deployment setting can reach.
2. **Configuration cannot weaken it.** Malformed verification keys stop
   the process at startup. An empty caller allow-list refuses every
   service.
3. **Routes are always mounted** (D22): a public probe sees the 401/403/503
   refusal, not a 404.
4. **Collection is reachable only through the route.** No other enqueue
   path exists; the job takes a run id that only the route creates, and
   re-checks flags and domain suppression.
5. **Per-caller quota** (with A-03 identity): at most N new runs per
   caller per hour, and one live run per domain (the lease). This is gate
   P4.
6. **Network gate (P4).** Before any flag is enabled outside local:
   - the deployment is a private service, or an ingress allow-list admits
     only Inroad services;
   - an unauthenticated probe from the public internet to
     `/v1/company-people*` is recorded as failing (refused or 503).

### 11.2 Flags (Stage 5, all `false`)

| Setting | When `false` |
|---|---|
| `PEOPLE_COLLECTION_ENABLED` | `POST` → `503 people_collection_disabled`; a queued job fails its run `collection_disabled` before any request |
| `PEOPLE_PROVIDER_FIRST_PARTY_ENABLED` | provider `disabled`; no provider → `503 no_people_providers_enabled` |
| `PEOPLE_READ_ENABLED` | `GET /v1/company-people` → `503 people_read_disabled` |
| `PEOPLE_SUPPRESSION_KEYS` | required whenever a people flag is on; missing → refuse to start |

### 11.3 HTTP

- `POST /v1/company-people/runs` `{domain, request_id}` → `202`.
  Idempotent; `409 request_id_conflict`; `409 domain_suppressed`; `422
  invalid_domain` (IP literals rejected); `dispatch_failed` on an enqueue
  error. Job id `people-run:{run_id}`.
- `GET /v1/company-people/runs/{id}` → status and summary. **No personal
  data.**
- `GET /v1/company-people?domain=&limit=&cursor=&include_not_current=`
  → `coverage` and `people` (each with affiliations, roles, channels,
  provenance, dates and read-time currency), plus `company_channels`.
  Keyset by `(first_observed_at, person_id)`; `limit` 1-50.
- No search by name, email or profile URL. No bulk export, and no delete
  endpoint (erasure is the operator function).

### 11.4 Worker

- `collect_company_people(run_id)`:
  1. claim (10 min TTL, 3 attempts);
  2. re-check flags, keyring and domain suppression;
  3. run `CompanyPeopleService` under a claim heartbeat;
  4. fenced `finish_run`.

  `RUN_TIMEOUT_SECONDS` is 120.
- `CompanyPeopleService` per provider:
  1. Acquire the fenced `(domain, provider)` lease. A live lease elsewhere
     gives `skipped / collection_in_progress`; a complete collection
     within 7 d gives `skipped / recently_collected`.
  2. Collect under a lease heartbeat.
  3. Persist in its own transaction.
- `apply_people_batch` is the only writer. Order:
  1. `bound_waits`;
  2. the idempotency check `(run, provider, epoch)`;
  3. the shared suppression lock;
  4. `lock_fenced_state`;
  5. the suppression re-check;
  6. pages and revisions, then persons by key, affiliations, roles,
     channels, evidence, absences;
  7. the state update.

  Errors reduce to closed codes, plus `lease_lost`.
- `recover_people_runs` cron runs every 5 min, with the PR #7 rules.
- The retention purge is **not** an arq job in the app process: it runs as
  the `people_retention` role from a separate scheduled command (gate P6).

## 12. Schema: table-by-table justification (D15)

The first draft proposed 15 tables. Each was checked for whether it could
be combined with another without losing auditability, identity safety,
suppression or erasure.

**Combined or removed (15 → 12):**

| Draft table | Outcome | Why nothing is lost |
|---|---|---|
| `people_status_events` | **Removed** | Listing status is now **derived at read time** from evidence sightings and absences (section 7A), so there are no stored transitions to audit. The audit trail is the immutable evidence and absence rows themselves. No manual lifecycle exists in v1, and erasure is audited on the suppression ledger. |
| `company_contact_channels` | **Merged into `contact_channels`** (`subject = person | company`) | One table and one evidence target instead of two. CHECK: `subject='person'` ⇔ `person_id IS NOT NULL`. Suppression by email covers both subjects with one lookup, and erasure deletes person-subject rows by `person_id`. |
| `people_erasures` | **Merged into `people_suppressions`** | Every erasure creates suppression rows anyway. Origin, request reference, `erased_at` and per-class counts become columns there. An opt-out without erasure is the same row type with `origin='opt_out'`. |
| `people_sources` | **Became `people_pages`** | The page registry and the parent of revisions were two views of one identity, `(domain, normalized_url)`. |

**The 12 tables:**

| # | Table | Identity | Why it must exist, and why it can't be merged |
|---|---|---|---|
| 1 | `people_runs` | `request_id` UNIQUE | A request's idempotency and the worker claim (`attempt`, `claim_expires_at`), per request. It cannot merge with state (2), which is per domain and outlives runs. No personal data. |
| 2 | `people_collection_states` | PK `(domain, provider)` | The fencing token (`lease_epoch`) and lease, which every batch locks first, plus the last attempt, usable and complete times (recollection skip) and the failure streak. Per domain, not per run. |
| 3 | `people_provider_attempts` | `(run_id, provider, lease_epoch)` UNIQUE | Batch idempotency (a replayed batch is `ALREADY_APPLIED`) and an append-only per-attempt audit that survives run purges. A JSONB column on runs would lose uniqueness per epoch. No personal data. |
| 4 | `people_pages` | `(domain, normalized_url)` UNIQUE | Registry candidates (source 1 in 6.1), the fetch-failure streak and the parent of revisions. Needed so revisions of one page group together for the absence rule. |
| 5 | `people_page_revisions` | `(page_id, revision_hash)` UNIQUE | Immutable record of what one version of a page listed, with `complete`. Evidence must cite the exact revision (provenance), and absences need `complete` per revision. It cannot merge with pages, which are mutable heads. |
| 6 | `persons` | `(domain, name_key)` UNIQUE | Domain-scoped identity, and the single anchor for erasure and `person` suppression. It is separate from affiliations because one person can have two kinds (staff and board); merging would either forbid that or duplicate the identity. |
| 7 | `person_affiliations` | `(person_id, kind)` UNIQUE | The person ↔ domain relation per kind, with its own observation window and evidence (the "listed as board" sighting). Roles hang off it, so a board title never mixes with a staff title. |
| 8 | `person_roles` | `(affiliation_id, title_key)` UNIQUE | Multiple dated titles per affiliation, kept, never overwritten (invariant 11). Folding titles into affiliations would make a title look permanent. |
| 9 | `contact_channels` | partial UNIQUEs: `(person_id, kind, value_key)` where person; `(domain, kind, value_key)` where company | A channel is a dated observation distinct from identity (invariant 8). It has its own retention (8.3), currency (60 d) and suppression key (email/profile). |
| 10 | `people_evidence` | `(target, revision_id, excerpt_sha256)` UNIQUE | Provenance for every affiliation, role and channel: exactly one target FK (CHECK), the revision, method and version, and the excerpt. Separate because one target has many sightings across revisions, and evidence is immutable while targets have widening windows. |
| 11 | `person_listing_absences` | `(person_id, revision_id)` UNIQUE | The "complete revision did not list them" observations behind the two-absence rule. They are not evidence (nothing was seen), so they cannot share evidence's exactly-one-target shape without nullable semantics. Append-only. |
| 12 | `people_suppressions` | partial UNIQUEs: `(kind, key_hmac, key_version)` where `record_type='suppression'`; `request_id` where `record_type='erasure_request'` | Suppression rows (with `subject_id` for rekeying and retirement) and the erasure-request audit rows (§8.4), separated by `record_type` with a CHECK per shape and a self-FK from suppression to request. It must outlive every row it suppresses, so it cannot live on any of them. |

**Guards.**

- Tables 3, 5, 10, 11 and 12 are append-only: UPDATE allowed only for
  listed columns, DELETE only via the definer functions.
- Tables 4, 6, 7, 8 and 9 are heads: identity columns fixed, observation
  windows only widen.
- All twelve refuse TRUNCATE.
- Tables 1 and 2 are mutable run state, as in PR #7.

**Other constraints.** CHECKs mirror every enum (a drift-guard test, as in
PR #7), lengths, `verification = 'unverified'`, `provider =
'first_party'`, the evidence exactly-one target, and channel subject
consistency. Foreign keys stay within people tables; none point at
`research_runs`, signal or ATS tables, and no existing table is altered
(tested). One migration in Stage 2, `down_revision = '0e7063f774f7'`.

## 13. Request budgets and operational safeguards

Policy lives in `app/domain/people_policy.py` (Stage 1), not env config.

| Scope | Limit |
|---|---|
| Run (one company) | **20 requests - the ceiling for everything**, 60 s |
| First-party provider | 20 requests, 20 per host, 50 s. Homepage 1 + robots 1 + probes ≤ 3 + people pages ≤ 6 + one-hop ABOUT/COMPANY ≤ 1 = 12 first attempts; the rest absorbs retries and redirect hops, all charged |
| Per response | 2 MiB compressed / 8 MiB decompressed, 3 redirects (each robots- and host-checked), 5 s connect / 10 s read, ≤ 2 retries on 502/503/504 |
| Extraction | ≤ 150 candidates per page, ≤ 100 accepted people per company per run, ≤ 3 channels per person, ≤ 2 evidence excerpts × 300 chars per target per revision |
| Recollection | not within 7 d of `last_complete_at` |
| Lease / claim | 3 min / 10 min |

`PeopleBudget`/`ScopedPeopleBudget` (`app/domain/people_budget.py`, new
file; `budget.py` is untouched):

- It checks run deadline, provider deadline, run cap, provider cap and
  host cap before counting anything, so a refusal changes no counter.
- Its error does not subclass `BudgetExceededError`, so it propagates
  through `SafeFetcher` unchanged, like `SignalBudgetExceededError`.

There is no global rate gate; per-host budget plus one lease per domain
bound site load, and the per-caller quota (P4) bounds abuse.

## 14. Test and validation strategy

- **Stage 1 (pure):** see section 17.
- **Stage 2 (Postgres):**
  - Migration round trip; isolation from existing tables; enum/CHECK
    drift guard.
  - Guards:
    - UPDATE of fixed columns;
    - widen-only windows;
    - TRUNCATE;
    - DELETE refused for a non-owner role;
    - DELETE allowed only inside the definer functions.
  - A DML-only role cannot delete, truncate or execute the purge or erase
    functions.
  - Fencing: stale epoch, expiry, takeover mid-batch, redelivery; replay
    idempotency; reverse-order convergence.
  - The absence rule.
  - **Suppression race:**
    - erasure committed during an in-flight batch leaves no row;
    - a batch committed before an erasure is fully erased.
  - Purge per section 8.3 row by row.
  - Erasure deriving and suppressing secondary keys.
  - Injected failure at every step leaving zero rows.
- **Stage 3 (extraction):** a synthetic corpus with positives, plus every
  negative named in sections 5-7. Each negative asserts nothing is
  stored and the correct counter moved.
- **Stage 4 (provider, mock site):**
  - Host pinning; off-host redirect; http-only refused.
  - RFC 9309 robots on 4xx, 5xx, 429 and network errors; per-hop robots.
  - Directives.
  - Source order, and revalidation of registry and stored-discovery URLs
    (an off-site, subdomain, query, disallowed or stale-root URL is never
    requested).
  - Exact budget accounting (`budget.requests_made == len(site.hits)`).
  - Zero requests to profile or attacker hosts.
  - A domain-suppressed run makes zero requests.
- **Stage 5 (orchestration and API):**
  - Every flag combination.
  - **`require_people_caller` refuses with every flag on**; the settings
    validator rejects the local bypass outside explicit `development`.
  - Every outcome; recovery; idempotency.
  - No personal data in run summaries.
  - **A log-capture test** asserting that no fixture name, title, email
    or profile URL appears in any record.
- **Stage 6 (live, manual):**
  - `validate_people_provider.py` is throttled and sequential, never runs
    in CI, refuses without the keyring, writes `--review-out` outside the
    repo, and applies suppression first.
  - The committed report is aggregates only.
  - **A human reviewer** judges precision. The bar is name ≥ 98% and
    title attribution ≥ 95% on ≥ 300 persons, with **zero** misattributed
    emails.
- **Every stage** keeps the suite, Ruff, format and mypy green, and
  `alembic check` clean once a migration exists. Targeted mutation tests
  cover identity, attribution, absence, suppression and scope code, using
  the PR #7 `PYTHONDONTWRITEBYTECODE` harness.

## 15. Follow-up issues (proposed, outside PR #8)

- **FU-1 (D9) - PR #5 people data retention.** `structured_facts` `LEADER`
  rows, their `evidence_excerpts`, and `source_documents` text for
  TEAM/LEADERSHIP/PEOPLE pages, all in this repo. Proposed scope:
  - a retention purge for those rows;
  - honoring `people_suppressions` in PR #5 extraction or at its read
    boundary;
  - an erasure path.

  Owner: sourcing. Recommended as production gate P8.
- **FU-2 (D14) - inroad-api collection practices.** Owner: inroad-api.
  It covers:
  - Olostep `site:linkedin.com/in` search and profile scraping;
  - Apollo/Hunter emails stored without confidence, provenance date or
    retention;
  - `people` and `raw_response` kept forever, with no opt-out or erasure.

  Platform-level compliance risk, to be raised with the owner, not
  changed here.
- **FU-3 (D2) - plan wording.** Update `six-month-plan.md` B-09 / BC-10 and
  the job-first flow so ranking and reachability sit with intelligence.
  Owner: inroad-docs.
- **FU-4 - Guard consolidation.** After PR #8, consider one shared
  history-guard design for PR #7 and PR #8. Not before; D7.

## 16. Remaining blockers

**Before Stage 1 starts (G0 → Stage 1):**

- B1: approval of this revision, including **D15-D18**. D18 fixes the
  suppression key messages that Stage 1 encodes. D15-D17 affect Stages
  2 and 5, but approving them now avoids reworking Stage 1 contracts.

**Before merging the disabled code (G6):** the PR #7 §15.1-equivalent bar,
plus the log-capture and fail-closed route tests.

**Production enablement gates** (none are satisfied by code in PR #8; each
is recorded here with date and owner when met):

- **P1 - legal and privacy.**
  - Legitimate-interest assessment; DPIA if required.
  - Retention periods (D5); the suppression-ledger period.
  - Transparency and notice obligations to listed people.
  - CCPA/UK/EU position; jurisdiction scope (D13).
- **P2 - database roles.**
  - Runtime role: DML without DELETE/TRUNCATE on people tables.
  - `people_retention` and `people_privacy_operator` roles with EXECUTE
    on one function each.
  - The owner role used only for migrations.
  - Verified by running the Stage 2 boundary checks as the real roles.
- **P3 - precision.** A human-reviewed precision sample meeting section
  14's bar, and `--review-out` deleted after review.
- **P4 - exposure.**
  - A-03 verification wired into `require_people_caller`.
  - A per-caller quota.
  - Private deployment or an ingress allow-list.
  - A recorded failing public probe.
- **P5 - opt-out and erasure.**
  - A named owner and runbook for requests (D11).
  - The `inroad.ai/bot` page describing people collection, with an
    opt-out and erasure contact.
- **P6 - retention purge.** Scheduled as `people_retention`; its first run
  is verified.
- **P7 - consumer contract.** A consumer exists, with a bounded cache
  TTL or erasure propagation. It never fetches profile URLs. It applies
  outreach suppression and caps (plan §16.6).
- **P8 - FU-1 resolved** (recommended).
- **P10 - HTTP request URLs in logs: fixed in code (Stage 4).**
  `app/core/logging.py` now:
  - puts httpx/httpcore at WARNING;
  - redacts every URL to scheme and host in any HTTP-client record
    (message, structured fields, exception text);
  - redacts exceptions raised by the HTTP layer wherever they are logged.

  Remaining gate - **deployment verification**: confirm that every
  production process (API and worker) logs through `configure_logging()`
  with no extra handler or log shipper that captures httpx records before
  the filter. Record it with a log sample from staging.
- **P9 - backups.**
  - Backup/PITR retention documented.
  - The keyring backed up separately.
  - An out-of-band erasure ledger, with restore-replay tested.

## 17. Staged plan and approval gates

Each stage ends with a written summary and **stops for approval**. No stage
commits, pushes, merges or enables anything without explicit approval.

| Stage | Scope | Exit gate |
|---|---|---|
| 0 | This design | **G0** (conditionally approved; this revision pending) |
| **1** | **Domain contracts and pure policy tests only** (below) | **G1** |
| 2 | Migration (12 tables), models, guard and definer functions, `app/db/people_*`, `apply_people_batch`, suppression lock; Postgres tests | **G2** (schema lock-in review) |
| 3 | `app/people/` extraction parsers and corpus | **G3** (negative-case review) |
| 4 | `app/services/first_party_people.py`; mock-site tests | **G4** (network-safety review) |
| 5 | Service, job, recovery sweep, settings flags (all false), routes behind `require_people_caller`, erase/purge scripts, log-capture test | **G5** (exposure and PII review) |
| 6 | Validation script, audit, report, README and CLAUDE.md updates | **G6** (merge disabled code) |

### Stage 1 - precise plan

**Allowed:** new pure modules under `app/domain/` and `app/people/`, and
new tests under `tests/`.

**Not allowed:**

- any migration, model or `app/db/` change;
- any provider, service or network call;
- any API route, schema module, job, worker or cron change;
- any setting or flag, including `app/core/settings.py`;
- any edit to an existing file. That includes `app/domain/budget.py`,
  PR #5 and PR #7 modules, `CLAUDE.md` and `README.md`. The one
  exception, if needed, is extending an existing boundary test's module
  list, which would be called out in the summary.

**New modules (all pure; stdlib plus existing pure `app/utils` and
`app/discovery` helpers only):**

1. `app/domain/people.py`
   - Section 5.1 enums.
   - Length constants.
   - Value types: `PersonKey`, `AffiliationObservation`,
     `RoleObservation`, `ChannelObservation`, `EvidenceRef`,
     `PageRevision`, and the `PeopleBatch` contract. `__post_init__`
     enforces:
     - exactly one evidence target;
     - `verification == unverified`;
     - subject/person consistency;
     - observed-at monotonicity of windows;
     - excerpt length;
     - no `vendor` provider.
   - Invariant error types.
2. `app/domain/people_keys.py`
   - `normalize_name`, `name_key_form`, `name_key`.
   - `normalize_title`, `title_key`.
   - `normalize_email` and an email `value_key`.
   - `normalize_profile_url` and a profile `value_key` (allow-list and
     path-shape check).
   - `revision_hash` over a canonical payload serialization.
3. `app/domain/people_acceptance.py`
   - `accept_name`, `accept_title` (section 5.3).
   - `classify_email(address, company_domain) -> person | company |
     refused(reason)`.
   - `is_protected_email_markup(fragment)` for Cloudflare, `[at]`/`(dot)`
     and similar forms (detect only, never decode).
   - The role-inbox list.
4. `app/domain/people_titles.py`
   - The lexicon (`TITLE_LEXICON_VERSION = "v1"`).
   - `label_title(title) -> (RoleFunction, RoleSeniority)` with the
     precedence table.
5. `app/domain/people_identity.py`
   - `resolve_people(candidates, *, domain)` implementing section 7
     rules 2, 3, 5, 8, 9 and 11, with counters.
   - `check_against_existing(resolved, existing, *, now)` implementing
     rule 4: function conflicts with a current role, and channels owned
     by another person.
   - Candidates and existing-state snapshots are plain dataclasses; Stage
     3 and Stage 2 will produce them.
6. `app/domain/people_listing.py`
   - `listing_status(sightings, absences, *, policy)` (section 7A rule:
     two complete-revision absences on the same page, ≥ 24 h apart, after
     the last sighting on that page; listed if any page still lists).
7. `app/domain/people_currency.py`
   - `assess_people_currency(...)` with blockers.
   - Asserts currency windows ≤ retention windows.
8. `app/domain/people_retention.py`
   - `RetentionPolicy` (provisional values, section 8.3).
   - `purge_decision(row_class, last_observed_at, now)` as the pure
     specification Stage 2's SQL must match (parity test in Stage 2).
9. `app/domain/people_suppression.py`
   - `SuppressionKind`, canonical length-prefixed encoding, and
     per-purpose subkeys (section 8.2).
   - `Keyring`: strict parse from a passed-in value (never env); one
     active version; `require_versions` fails closed.
   - `SuppressionKey` and `keys_for(...)` across all versions.
   - `derive_erasure_identifiers(...)`.
   - `retirable_versions(...)`.
   - Domain kind is plaintext.
10. `app/domain/people_policy.py`
    - `PeopleFetchPolicy` (satisfies `FetchPolicy`),
      `PeopleProviderLimits`, `PeopleCollectionPolicy` (section 13
      numbers, `__post_init__` validation that first attempts fit the
      ceiling), extraction limits.
    - `PROBE_PATHS` (exactly three constants).
11. `app/domain/people_budget.py`
    - `PeopleBudget`, `ScopedPeopleBudget`, `PeopleBudgetExceededError`
      (not a `BudgetExceededError` subclass).
12. `app/domain/people_outcomes.py`
    - `PeopleFailureCode`, mappings from `DiscoveryFailureReason` and
      HTTP status.
    - Provider outcomes, skip reasons, `PeopleProviderReport` invariants,
      `derive_people_verdict`, run error codes.
13. `app/people/__init__.py`, `app/people/scope.py`
    - `CurrentSite`, `FetchTarget` (only constructible by `revalidate`).
    - `revalidate(url, *, site, source, robots_allows) -> FetchTarget |
      Rejection` (section 6.1 steps 1-8). Robots is an injected
      predicate, so the module stays pure.
    - `reusable_discovery_urls(stored_root, urls, site)` (whole-record
      discard rule).

**Tests (all pure, no DB, Redis or network):**

- `test_people_keys.py`:
  - honorifics and suffixes;
  - parentheses and former names;
  - diacritics (key vs display);
  - NFKC;
  - full-length digests;
  - email IDNA;
  - every profile host and shape, and rejected shapes;
  - revision-hash order independence;
  - property tests for idempotence.
- `test_people_acceptance.py`:
  - headings, aliases and stoplist;
  - digits, commas and all-caps;
  - sentence titles;
  - role inboxes, personal domains and subdomains;
  - every protected-markup form detected and never decoded.
- `test_people_titles.py`: a lexicon table; precedence; `unknown`
  fallback; negatives ("Sales" alone, "Financial Advisor" is not an
  `advisor` affiliation).
- `test_people_identity.py`:
  - same-page title conflict (drop all);
  - cross-page function conflict (drop) vs same function (merge);
  - variants not merged;
  - shared channel attached to neither;
  - staff and board on one person;
  - no cross-domain merge.
- `test_people_listing.py`:
  - incomplete revisions ignored;
  - < 24 h ignored;
  - absences before the last sighting ignored;
  - multi-page listing;
  - order independence.
- `test_people_currency.py`: boundaries at 60/90 d; superseded roles;
  title ties; windows ≤ retention asserted.
- `test_people_retention.py`: every section 8.3 row, at boundaries.
- `test_people_suppression.py`:
  - key messages fixed (golden vectors with a test key);
  - all key versions checked;
  - missing keyring raises;
  - erasure key derivation includes secondary keys;
  - collisions only over-suppress (simulated).
- `test_people_policy.py`, `test_people_budget.py`:
  - check-before-charge;
  - run, provider and host caps;
  - deadlines;
  - the error does not subclass `BudgetExceededError`.
- `test_people_outcomes.py`: exhaustive failure mapping; report
  invariants; verdict table.
- `test_people_scope.py`:
  - each revalidation rule;
  - stored-discovery whole-record discard;
  - www mapping;
  - http-to-https same site;
  - every profile URL and channel value rejected (property test);
  - `FetchTarget` not constructible elsewhere.
- `test_people_boundaries.py`: an AST import scan proving
  `app/domain/people*` and `app/people/` import no `httpx`, `httpcore`,
  `sqlalchemy`, `asyncpg`, `redis`, `arq`, `fastapi`, `pydantic`,
  `app.net`, `app.db`, `app.core.settings` or `app.services`.

**Stage 1 exit (G1):**

- The full suite, Ruff, format and mypy are green.
- `git diff --stat` shows only new files.
- A summary lists every contract, any deviation from this document, and
  open questions.
- Nothing is committed without approval.

### Stage 1 - as built (awaiting G1)

New files only; no existing file changed.

**Modules.** The 13 planned modules (12 under `app/domain/`, plus
`app/people/scope.py`), and `app/people/__init__.py`.

**Tests.**
- 14 test files (`tests/test_people_*.py`): the 13 planned plus
  `test_people_contracts.py` for the `PeopleBatch` contract.
- One helper file, `tests/people_helpers.py`. It holds fixed, public test
  keys and invented names.
- No new dependency. The property-style tests use seeded `random`
  generators, because `hypothesis` is not a project dependency and
  CLAUDE.md requires asking before adding one.

**Where the code is stricter than, or makes precise, the text above:**

- Rule 2 is scoped per affiliation kind.
- Rule 9 is run-wide, and a person with more than 3 distinct channels
  gets none.
- `channel_owned_by_other` rejects the whole name.
- Listing `unknown` means no sighting at all.

All four are folded into sections 5.4, 7 and 7A.

**Additions not named in the plan:**

- `robots_failure_for_status` encodes RFC 9309 for the provider.
- `ERASURE_SCOPE_STATEMENT` holds the reviewed wording of what erasure
  does and does not do.

**Scope detail.** `revalidate` strips surrounding whitespace from a
candidate URL (as browsers do for `href`). It rejects:

- embedded whitespace or control characters;
- percent-encoded `.`, `/`, `\` and NUL;
- backslashes.

## 18. Stage 2 pre-implementation audit (2026-10-21)

### 18.1 Erasure-request tracking needs its own table (D19, proposed)

The question was whether one erasure request that adds several
suppression keys can be tracked atomically and unambiguously inside
`people_suppressions` (the D15 `record_type` design). **It cannot be done
safely**, for three reasons:

- **A request has a lifecycle; a suppression row does not.** Stage 2
  requires a visible completion state and idempotent retry of an
  interrupted erasure. A request therefore moves from `received` to
  `completed` and gains its counts and a retry fingerprint. A suppression
  row is an immutable ledger entry. Putting both in one table means:
  - per-`record_type` exceptions in the append-only guard (an UPDATE path
    on a history table);
  - a dozen nullable polymorphic columns;
  - CHECKs that say "these columns exist only for that kind of row".

  Each of these is a place a later change can weaken the ledger.
- **Ambiguity under retry.** A retry of the same request must find
  exactly one request record and compare a fingerprint. With mixed rows,
  that is a partial-unique lookup on a table whose other rows have no
  request id.
- **Completeness.** There is no constraint that says "every suppression
  belongs to exactly one request" unless the request is its own row that
  suppressions point at.

**Proposal: 13 tables.** Add `people_erasure_requests`:

- one row per request, with `id` (the caller's request UUID),
  `request_ref` (a ticket reference, restricted to `[A-Za-z0-9._:-]{1,64}`
  so it cannot hold a name or email), `status` (`received` |
  `completed`), `received_at`, `completed_at`, `executed_by`, a retry
  `fingerprint` (sha256 over the request's own HMACs, never plaintext),
  and per-class delete counts;
- `people_suppressions.erasure_request_id` is `NOT NULL` and references
  it with `RESTRICT`. **Every** suppression - an erasure, an opt-out with
  nothing to erase, or a domain opt-out - is added by exactly one request,
  in the same transaction as the request's completion;
- the request row is guarded: identity columns are fixed, completion
  fields are set once, and a CHECK ties `status` to the completion fields,
  so `completed` can never revert.

Nothing else from D15 changes. This replaces the `record_type` design in
§8.4 and §12 row 12.

### 18.2 Role separation

- **What exists locally.** `inroad` is a superuser and owns every table,
  so the default test connection cannot demonstrate separation.
- **How Stage 2 proves the intended privileges.** It creates a scratch
  database migrated by a **non-superuser owner role**, then creates
  separate runtime, retention and operator roles.
  `app/db/people_privileges.py` applies the grants; it is the same
  statement list production would run. Each role is then exercised:
  allowed actions succeed, forbidden ones get `permission denied`.
- **Production blocker (P2, unchanged).** The deployment must actually
  run with these roles: migrations as the owner, the app as runtime,
  scheduled purge as retention, and erasure as operator. The owner must
  not be a superuser, because `SECURITY DEFINER` functions run with the
  owner's rights. The migration creates no roles and grants nothing
  beyond revoking `EXECUTE` from `PUBLIC`.

### 18.3 Where people data can live

| Location | People data? | Covered by |
|---|---|---|
| `persons`, `person_affiliations`, `person_roles`, `contact_channels`, `people_evidence`, `person_listing_absences`, `people_pages`, `people_page_revisions` | yes | retention purge + erasure |
| `people_suppressions` | HMACs only (domain kind: plaintext company domain) | kept while the objection stands (P1) |
| `people_erasure_requests` | no (ticket reference shape-restricted; fingerprint over HMACs) | kept with the ledger |
| `people_runs`, `people_collection_states`, `people_provider_attempts` | no - domain, codes and integer stats only; a CHECK rejects any string in `stats` other than failure-code-shaped values | 365-day operational purge |
| Python exceptions and logs | no - every guard and definer error names a table or code only; the persistence layer logs codes and SQLSTATEs | tested |

No JSON column can hold a person value. Every free-text column has a
length CHECK; every categorical column has an enum CHECK.


## 19. Stage 2 - as built (awaiting G2)

### 19.1 Schema

Migration `b06e02a4656b` (down: `0e7063f774f7`) adds 13 tables in
`sourcing`. The 13th, `people_erasure_requests`, is D19 (18.1). Everything
else is unchanged: tested by an upgrade/downgrade/upgrade shape
comparison, and by a check that no people foreign key leaves the people
tables.

The text-length and enum CHECKs are listed in section 12. In addition:

- **Contact channels.**
  - `contact_channels` has one owner per `(domain, kind, value_key)`.
  - It has a composite FK `(person_id, domain)` → `persons(id, domain)`,
    so a person's channel is always on that person's domain.
  - `verification = 'unverified'` is the only value.
- **Evidence.** `people_evidence` has exactly one target (CHECK), and
  partial unique keys per target type.
- **Attempt stats.** `people_provider_attempts.stats` has a CHECK that
  allows integer counters and code-shaped strings in `limits_hit` only.
  Names, emails or nested objects are refused (tested).
- **Suppressions.** `people_suppressions.erasure_request_id` is NOT NULL,
  RESTRICT.

### 19.2 Guards and functions

**Guards.**

- `people_row_guard()` is deny-by-default: every column not named in the
  trigger's arguments is immutable. The rules are `free`, `to_null`,
  `set_once`, `widen_min`, `widen_max` and `only_true`.
- DELETE is allowed only when `current_user` owns the table. In
  practice that means only inside the definer functions once the
  application runs as a non-owner (P2).
- `people_truncate_guard()` refuses TRUNCATE on all 13 tables.

**Definer functions.** All have `SET search_path = pg_catalog, pg_temp`,
schema-qualified bodies, no dynamic SQL, and `EXECUTE` revoked from
`PUBLIC` (all tested).

- `people_erase_register(request_id, ref)`:
  - received;
  - idempotent;
  - a different ref is PE001.
- `people_erase_preview(...)`: read-only; returns every identifier of each
  directly matched person.
- `people_erase(...)`: one transaction, with these properties:
  - It runs under the exclusive people write lock.
  - It re-matches and refuses with PE002 if a derived identifier is
    missing.
  - It deletes child-first with foreign keys enforced.
  - It adds suppressions (HMAC only) and completes the request with
    counts, `executed_by = session_user`, and a fingerprint over the
    request's own (non-derived) keys.
  - A replay with the same keys returns the stored counts (`replayed`);
    with other keys it is PE001.
  - An interrupted call rolls back whole, and the request stays
    `received`.
- `people_purge(limit)`:
  - bounded chunks (1-10000), the same exclusive lock, no caller-supplied
    clock;
  - returns per-class counts plus `more_remaining`.
- `people_retention_overdue()`: per-class counts still owed, used for
  verification.

**Python wrappers** live in `app/db/people_privacy.py`, and the
privileges in `app/db/people_privileges.py`.

### 19.3 Ingest

`app/db/people_ingest.apply_people_batch` follows the 11-step order in its
docstring. Additions to section 11:

- The person's `name_key` must equal `name_key(display_name)`, so a batch
  cannot slip past an any-domain suppression.
- A page is stored only if it is cited by a written observation, or is a
  complete revision of a page already on record (needed for absences). A
  page that listed only suppressed or quarantined people is not stored.
- A batch observed more than 90 days ago is refused whole
  (`stale_observation`).

### 19.4 Verification

- 2,149 tests pass: 1,629 existing plus 520 people tests (433 from
  Stage 1).
- Ruff, the format check and mypy are clean.
- `alembic check` shows no drift.
- 27 targeted mutations, all killed:
  - 17 Python: ingest, lease and privacy;
  - 10 SQL: guards, erase, purge and revoke.

### 19.5 Role separation

The role test applies to a scratch database migrated by a non-superuser
owner, with the grant statements from `people_privileges.py`. Results:

- **runtime** ingests a full batch. It is refused (42501) DELETE,
  TRUNCATE, INSERT into suppressions, every definer function,
  `session_replication_role`, and disabling a trigger.
- **misgranted** (DELETE granted by mistake) is still refused (55000) by
  the guard.
- **retention** can only purge.
- **operator** can only register, preview and erase, and is recorded as
  `executed_by`.
- **no-grant** role can execute nothing.

**Production blocker P2 is unchanged.** The deployment must use these
roles, with a non-superuser owner.


## 20. Stage 3 - as built (awaiting G3)

Stage 3 here covers the original plan's Stages 3 and 4 together:
extraction plus the fetching provider. Orchestration, the worker job, the
API, settings and flags remain Stage 4+.

### 20.1 Pre-implementation findings

None of these required a shared-infrastructure change.

1. **Publication timestamps.** The approved schema and the
   `PageObservation` contract have no publication time, and the design
   forbids `dateModified`. Only observation time is recorded. Adding a
   publication field needs a migration and a decision.
2. **Company inboxes outside person cards.** The evidence `method` CHECK
   allows only `jsonld_person`, `microdata_person` and `repeated_card`.
   Stage 3 therefore takes company inboxes only from inside card sets. A
   page-level inbox needs a new method value (a migration); deferred.
3. **Homepage and robots.txt.** These are now FetchTargets too, via
   `site_root_target` / `robots_target`, each validated to the domain or
   its www variant. The provider has exactly one fetch call site, and it
   takes a FetchTarget (tested by AST).
4. **Robots first.** Unlike PR #7, robots.txt is read before the homepage.
   A redirect to the other www variant is refused, that variant's
   robots.txt is read, and the homepage is retried there, once. That costs
   up to 4 requests to establish the site, inside the 20-request ceiling.
5. **The shared discovery classifier is unchanged** (the research pipeline
   depends on it). A people-specific classifier lives in
   `app/people/pages.py`.
6. **Logging blocker (platform-wide, pre-existing).** The root logger runs
   at INFO, and httpx logs every request URL at INFO ("HTTP Request: GET
   <url>"). A people page URL can name a person (`/team/jane-doe`). The
   fix is one line in shared `app/core/logging.py` (httpx/httpcore at
   WARNING), and it changes logging for every feature, so it was **not**
   made here. It is required before people collection is enabled
   (**gate P10**). The application's own logs carry no personal data
   (tested).

### 20.2 Modules

- **`app/people/pages.py`** (pure): leadership, board, advisors, team and
  about classification, by whole path segment or exact anchor phrase.
  Careers, blog, press, customer, legal and similar paths are never people
  pages.
- **`app/people/extract.py`** (pure, BeautifulSoup only): JSON-LD Person,
  schema.org/Person microdata, and repeated cards.
  - **Card sets** need at least two cards with exactly one name each. A
    default (staff) section also needs at least two cards whose titles
    carry a role term. Board and advisor sets need only their explicit
    heading.
  - **Excluded regions and sections:** testimonial, customer, investor,
    speaker and author.
  - **JSON-LD authors** on article pages are dropped, as are people who
    work elsewhere.
  - **Emails:** protected or obfuscated markup is refused (counted), and
    personal or lookalike domains are refused. A personal address outside
    every card is unattributed (counted, never attached). Phone numbers
    are never read.
  - **Excerpts** are the name line plus the title line only. No biography,
    page body or JSON-LD document is kept.
  - **Revision identity** is the extracted payload, so markup noise does
    not create revisions.
- **`app/people/assemble.py`** (pure): Stage 1 resolution across pages,
  plus **the ambiguous-page rule**. A page holding any ambiguous name
  contributes no person channel at all. It also enforces the people cap
  and builds the batch through the Stage 1 contract.
- **`app/services/first_party_people.py`**: the provider.
  - **Site establishment:** robots first (RFC 9309), then the homepage
    pinned to the robots host, with robots checked on every hop.
  - **Candidates**, in order: the registry, homepage links, then
    revalidated stored discovery. The three probes are used only when
    nothing else was found, and at most one page is added one hop from an
    about page.
  - **Pages:** html only, size-capped, host-pinned, robots-checked per
    hop, and meta/X-Robots directives honored.
  - **Outcomes:**
    - unavailable is `robots_unavailable` or a network code;
    - blocked is `robots_disallowed`;
    - empty is `succeeded` with zero people;
    - no pages is `no_sources`;
    - partial carries its code;
    - failed carries its code.
- **`app/db/people_hints.py`**: the registry (people's own pages) and a
  recent, schema-checked stored discovery. Only URLs are returned.

**Stage 1 contract additions (people-owned, no migration):**

- `PeopleProviderStats` gained `channels_unattributed`,
  `channels_dropped_ambiguous_page` and `pages_failed`. The attempt-stats
  CHECK already accepts integer counters.
- `CandidateSource` gained `SITE_ROOT` and `ROBOTS_TXT`.
- The lexicon gained `ROLE_NOUNS`, which affects only title-versus-name
  detection, not labels, so `TITLE_LEXICON_VERSION` is unchanged.

### 20.3 Verification

- Full suite, Ruff, format check and mypy are green. `alembic check` is
  clean (no schema change in Stage 3).
- Provider tests against a scripted site cover: robots first, 5xx/429 as
  disallow, 404 as allow-all, a disallowed site, a disallowed people page,
  redirects into disallowed paths, apex→www, off-site homepage and page
  redirects, meta and X-Robots-Tag directives, probes as a last resort,
  `no_sources`, an empty success, hint revalidation, the one-hop cap,
  partial results, budget exhaustion, and exact accounting
  (`budget.requests_made == len(site.hits)`) with retries and redirects.
  They also prove that nothing extracted is ever requested.
- Integration tests run provider → `apply_people_batch` against real
  Postgres:
  - the contract is unchanged;
  - repeated observations are idempotent;
  - an older observation never replaces newer state;
  - an ambiguous page persists no contact;
  - a failed run persists its attempt only;
  - hints load correctly.
- Mutation testing: 20 targeted mutations (extraction, assembly, provider,
  scope), all killed after four tests were added for the initial
  survivors.


## 21. Stage 4 - as built (awaiting G4)

### 21.1 P10

**The leak.** The shared logging configuration ran the root logger at
INFO, and httpx logged every request URL there, so a person-naming page
path or query reached the logs.

**The fix** (`app/core/logging.py`):

- `configure_logging()` sets httpx and httpcore to WARNING.
- `HttpUrlRedactionFilter` sits on the root handler, so it sees propagated
  records too. For records from httpx, httpcore, h11 or app.net, it
  rewrites the message and the string structured fields with
  `redact_urls()` (scheme://host/[redacted]).
- For any record whose exception chain includes an exception from those
  modules, it replaces the exception text with a redacted rendering.

**Application loggers are untouched** (tested).
`tests/test_logging_redaction.py` uses invented names and secret query
values through real httpx requests: a success, a redirect, a 404 and a
connection failure via SafeFetcher, plus wrapped exceptions and
structured fields.

**No other behavior changes.** The full suite (research, ATS, PR #7) is
unchanged and green.

### 21.2 Page completeness and absence

`app/people/extract.PageCompleteness` classifies every page that was
fetched and parsed:

| State | Meaning | Can record absences |
|---|---|---|
| `confident` | supported people structure, at least one accepted person, whole page read, no cap | yes |
| `truncated` | page over the size limit or candidate cap | no |
| `unsupported_layout` | no supported people structure (prose, script-rendered) | no |
| `zero_accepted` | people structure seen, nobody accepted | no |
| `ambiguous` | the page holds a name ambiguous in this run (set at assembly) | no |

**Pages that never reach parsing.** Robots-blocked, directive-skipped,
unavailable, failed and over-budget pages produce **no** page observation
at all. A parser exception is isolated to its page
(`pages_extraction_failed`). The run is partial, or failed if no page
parsed.

**When an absence is recorded** (`app/db/people_ingest._record_absences`).
Only when all of these hold:

1. The revision is complete, meaning confident.
2. The earlier sighting on the same page was read by the same extractor
   version (comparable).
3. It is not a collapse. If more than half of the page's previously
   listed people, and more than one, would be absent at once, nothing is
   recorded for that revision (`absences_withheld`). A layout change is
   likelier than an exodus; those people age out by retention instead.

A zero-person result never yields an absence, because it is never
confident.

**When someone stops being listed** - superseded by section 23 (D20).
History: G4 closure (section 22.1) found the following.
Stage 4 originally read both ends of an absent revision's observation
window as two absence observations. The G4 audit proved that unsafe: a
non-qualifying observation (truncated or ambiguous) with the same payload
widens the window, and one confident scan plus one truncated scan a day
later retired a person. That derivation is removed. Listing is now derived
from sightings only.

### 21.3 Orchestration (`CompanyPeopleService`)

A worker-independent service. `run(run_id)`:

- claims the run and holds a claim heartbeat;
- checks suppression before fetching (keyring covers the ledger; domain
  not suppressed);
- takes a fenced lease tied to the claim attempt, and skips the run if
  another collection is in progress or one completed recently;
- loads hints, then runs the provider under a lease heartbeat;
- persists with `apply_people_batch` (suppression and fencing re-checked
  inside the transaction);
- finishes the run with the verdict.

`recover()` abandons runs whose attempts are exhausted and returns the
stale ones to re-run.

**Timing invariant (G4).** The constructor refuses a configuration where
run timeout plus the cancellation allowance does not fit inside both the
lease TTL and the claim TTL (section 22.2).

**Cancellation.** At any point, nothing is half-written. The claim and
lease expire, and a retry runs under a new attempt and epoch. **A lost
claim or lease** cancels the work, and nothing from that worker lands.

### 21.4 Verification

- Full suite, Ruff, format check and mypy are green. `alembic check` is
  clean (no schema change).
- `tests/test_people_orchestration.py` runs on real Postgres with
  scripted sites and no network. It covers:
  - claim and lease contention;
  - takeover during fetching and during persistence;
  - cancellation during fetching and during persistence;
  - recovery after worker death, and abandonment;
  - erasure and opt-out racing a collection;
  - suppression before fetching, and a fail-closed keyring;
  - retry after a partial run;
  - reordered observations;
  - an incomplete parse followed by a complete one;
  - two complete scans 24 hours apart, versus closer;
  - zero-person and ambiguous pages, the collapse guard and extractor
    comparability;
  - bounded evidence;
  - erasure and purge eligibility of collected data.
- **Mutation testing:** 22 targeted mutations (logging, completeness,
  absence rules, orchestration), run against a verified-green baseline.
  - **21 killed.**
  - **One survivor, accepted: the lease heartbeat.** Stage 1 policy
    requires the lease to outlast the provider deadline, so a valid
    configuration cannot outlive its lease during collection. The
    heartbeat only guards the persistence margin, and persistence-time
    fencing would refuse a lost lease anyway.
  - **The claim heartbeat is killed** by a run held past a short claim TTL.
- **Harness fix.** A first mutation pass ran while one unrelated test
  (an outdated boundary allow-list) was failing, which made every mutation
  look killed. That pass was discarded. The harness now refuses to run
  unless the unmutated suite is green.


## 22. G4 closure review (2026-10-21)

### 22.1 Absence observations

**Question.** Does each end of an absent revision's observation window
(`first_observed_at`, `last_observed_at`) correspond to a distinct,
successfully completed, confident page observation?

**Answer: no.** `tests/test_people_absence_audit.py` shows what moves the
window:

| Scenario | Window moves? | Endpoint qualifying? |
|---|---|---|
| idempotent replay (same run, epoch) | no (`already_applied`) | - |
| failed retry | no (failed batches carry no pages) | - |
| partial retry, confident page | yes | yes |
| partial retry, **truncated page with the same payload** | **yes** | **no** |
| **ambiguous page** (cross-page conflict) with the same payload | **yes** | **no** |
| older observation arriving after a newer one | start moves earlier | the time is real, the qualification unknown |
| revision reused without a fetch | impossible (only `apply_people_batch` writes revisions, from fetched pages) | - |
| layout change | new or no revision; nothing recorded | - |
| unchanged contents, two confident scans | yes | yes, but indistinguishable from the bad cases |

`complete` is a set-once flag on the revision, not per observation. So
neither end of the window proves a qualifying scan. The decisive test (one
confident scan, then a truncated scan with the same payload a day later)
produced `no_longer_listed` under the Stage 4 derivation. Even the Stage 2
single-endpoint reading is unsafe: `last_observed_at` can be moved forward
by a non-qualifying observation.

**Interim (implemented at G4, replaced by D20 in section 23).** Absence
transitions were withheld
(`ABSENCE_TRANSITIONS_WITHHELD` in `app/db/people_ingest.py`).

- Listing is derived from sightings only: `listed` once sighted, never
  `no_longer_listed`.
- Absence rows are still written as raw facts.
- Effect: people age out through retention (90 days unobserved) instead
  of being marked departed. Role changes are accepted once the old role
  leaves its currency window. There is no false departure.

**Proposed minimal migration (NOT implemented; awaiting approval):**
`people_page_observations`. One row per **qualifying** page observation:
a page whose batch observation is complete, meaning confident and not
ambiguous.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `revision_id` | uuid NOT NULL, FK `people_page_revisions` RESTRICT | the exact revision observed |
| `people_run_id` | uuid NULL, FK `people_runs` SET NULL | audit |
| `lease_epoch` | bigint NOT NULL | with the run, identifies the applied attempt |
| `observed_at` | timestamptz NOT NULL | the batch's clamped observation time |
| `extractor_version` | text NOT NULL, 1-16 chars | comparability |
| `created_at` | timestamptz | |

- **Constraints and indexes:** UNIQUE `(revision_id, people_run_id,
  lease_epoch)`, so a replay adds nothing; index `(revision_id,
  observed_at)`; index `observed_at` (retention).
- **Guards:** append-only history guard (`to_null:people_run_id`);
  TRUNCATE guard.
- **Writer:** `apply_people_batch` only, inside the existing fenced
  transaction, one row per complete page observation. No other table or
  column changes.
- **Derivation once approved.** For a person with an absence row on
  revision R, the absence observations are the `people_page_observations`
  rows of R that:
  - were observed after the person's last sighting on that page; and
  - were read by an extractor version comparable with that sighting.

  Each row is an independent qualifying scan. The two-absence, 24-hour
  rule is unchanged.
- **Retention and erasure.** `people_purge` and `people_erase` delete
  these rows child-first with their revision (and purge rows older than
  90 days on their own). `people_retention_overdue` gains the class.
  These are `CREATE OR REPLACE` of the existing definer functions, with
  the same hardening (fixed `search_path`, schema-qualified, `EXECUTE` not
  granted to `PUBLIC`).
- **Privileges.** `app/db/people_privileges.py` gains runtime
  INSERT/SELECT on the table.
- **Alternative rejected.** An `observed_at` column on
  `person_listing_absences`. One row per (person, revision) cannot hold
  several scans without changing the uniqueness of a guarded history
  table.

### 22.2 Lease-heartbeat safety

**Protected operation:** from lease acquisition to the persistence fence
check (`lock_fenced_state`). After the check, the transaction holds the
state-row lock until commit, so an expiry cannot admit a concurrent
writer: a takeover's UPDATE waits behind the lock.

**Default bounds:**

| Component | Bound |
|---|---|
| Hints load | 2 indexed reads |
| Provider: network | 50 s deadline. Every fetch, retry and redirect hop runs inside `wait_for(remaining)` and is charged to the budget |
| Provider: parsing | Synchronous; at most 7 pages, each at most about 2.2 s (measured on a 2,000,000-char page), so at most about 15 s total and 2.2 s per uninterruptible step |
| Persistence | Advisory and row lock waits at most 10 s each (`lock_timeout`); each statement at most 30 s (`statement_timeout`) |
| Whole run | `RUN_TIMEOUT_SECONDS` = 120 s caps claim → finish, including all of the above |
| Cancellation | At most one parse step plus a rollback: `CANCELLATION_ALLOWANCE_SECONDS` = 30 s |
| **Maximum protected duration** | **120 + 30 = 150 s** |
| Lease TTL / renewal | 180 s / every 60 s |
| Claim TTL / renewal | 600 s / every 200 s |

**The gap, now closed.** This redundancy depended on a configuration
nothing enforced; a longer run timeout or a shorter lease would break it.
`CompanyPeopleService` now refuses any configuration where `run_timeout +
cancellation_allowance` exceeds the lease TTL or the claim TTL (tested).
The lease heartbeat now also covers the hints load.

**Proof of redundancy (tested).** With every lease and claim renewal
disabled, a run held close to its full timeout (fetching held, then
persistence delayed) still persists and finishes.

**Mutation results (verified-green baseline).** Removing either heartbeat
is detected only through effects that do not touch safety:

- *Lease heartbeat:* a superseded worker is told promptly (within one
  renewal interval) and reports `lease_lost`. Without it, the worker keeps
  fetching and parsing until its run timeout, then fails as
  `unexpected_error`. It writes nothing either way.
- *Claim heartbeat:* only the redundancy test's assertion that renewal
  was attempted.

**Conclusion.** The heartbeats are defense in depth plus prompt takeover
detection. Correctness rests on the fences, and availability on the
enforced timing invariant.

### 22.3 Stage 5 access-control contract (built; A-03 verifier wired)

1. **Every `/v1/company-people*` route** (create run, run status, read)
   depends on `require_service_caller` for its scope.
   - It accepts only an A-03 service JWT:
     - Ed25519 (`EdDSA`) signature valid under a configured public key,
       selected by the token's issuer and required `kid`;
     - the issuer trusted and allowed to assert the token's subject;
     - `aud` = `inroad-sourcing`;
     - `exp`, `nbf` and `iat` valid with 30 s leeway, lifetime at most
       15 minutes;
     - caller on the route's allow-list of Inroad services;
     - the route's scope (`people:collect` or `people:read`).
   - Missing, invalid or out-of-scope gives 401/403.
   - With no verification keys configured, every request gets
     `503 service_auth_unavailable`.
2. **Flags never grant access.** `PEOPLE_COLLECTION_ENABLED` and
   `PEOPLE_READ_ENABLED` are evaluated only after authentication succeeds.
   With a flag on and no valid token, the result is still 401/403/503.
3. **No environment authorizes anybody.** There is no local bypass: not
   `ENV=development`, not a loopback peer, not a header. A request without
   a verified token is refused in every environment (D22).
4. **No unauthenticated dispatch path.**
   - Runs are created only by the authenticated create route.
   - The arq job takes a run id, never a domain.
   - The recovery sweep only re-enqueues existing runs.
   - Nothing creates a run from unauthenticated input.
   - Enqueueing requires Redis, which is private infrastructure.
5. **Read minimization.** Reads are by domain only: no search by name,
   email or profile URL, and no bulk export. Run status carries no
   personal data. Suppressed keys are filtered on read.
6. **Production requirements (gate P4, unchanged).**
   - A per-caller quota keyed by the authenticated service identity, not
     by IP.
   - Private deployment or an ingress allow-list.
   - A recorded failing unauthenticated probe from the public internet.


## 23. Stage 4.5 - independent page observation evidence (D20, as built)

### 23.1 Schema

Migration `796520d6c692` (down: `b06e02a4656b`) is additive and touches
`sourcing` only. It adds `people_page_observations`, the 14th people
table:

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `revision_id` | uuid NOT NULL → `people_page_revisions` RESTRICT | the exact revision scanned |
| `people_run_id` | uuid NULL → `people_runs` SET NULL | the collection run |
| `lease_epoch` | bigint NOT NULL, ≥ 1 | the fenced attempt |
| `observed_at` | timestamptz NOT NULL | the batch's observation time, clamped to the DB clock |
| `extractor_version` | text NOT NULL, 1-16 chars | |
| `created_at` | timestamptz | |

- **Uniqueness:** `(revision_id, people_run_id, lease_epoch)`, one row per
  revision per applied attempt.
- **Indexes:** `(revision_id, observed_at)` for chronology, `observed_at`
  for retention, `people_run_id`.
- **Guards:** a row guard that is deny-by-default (only the run FK's SET
  NULL is allowed; DELETE only as the owner, i.e. inside the definer
  functions) and a TRUNCATE guard.
- **Privileged functions.** `people_erase`, `people_purge` and
  `people_retention_overdue` are replaced with `CREATE OR REPLACE`,
  keeping the same signatures. So ownership, `SECURITY DEFINER`, the fixed
  `search_path`, the PUBLIC revoke and existing grants are untouched (all
  tested). Their only change is handling the new table.
  - Erase deletes the observations of every revision it removes, and keeps
    those still needed by other people's evidence or absences.
  - Purge deletes observations older than 90 days, and never purges a
    revision that observations still reference.
  - Overdue reports `page_observation`.
  - `people_erase_preview` is unchanged: it returns identifiers, and
    observations are not identifiers.
  - Downgrade restores the previous bodies byte-for-byte (tested by
    comparing source digests).
- **Grants:** `app/db/people_privileges.py` gives the runtime role
  `SELECT, INSERT` only on the new table.

**Note:** observation deletions are not a separate count in the purge or
erasure results (that would change the function signatures and drop
grants). The `overdue()` class verifies purge instead.

### 23.2 How independent fetch evidence is established

The provider-to-persistence contract could not prove "fetched in this
attempt", so it gained three people-owned fields:

- **`PageObservation.fetched`** and **`PageObservation.extractor_version`.**
  The contract refuses a `complete` page without both. Assembly sets them
  for every page, because `extract_people` is only ever given bodies the
  provider fetched in this run.
- **`PeopleBatch.lease_epoch`.** Orchestration stamps it the moment the
  provider returns, with the epoch of the fenced lease the pages were
  fetched under.

**When `apply_people_batch` records an observation.** Only inside the
fenced transaction, after the suppression and lease checks, and only when
all of these hold:

- `batch.lease_epoch == lease.epoch`;
- the page is complete (confident and not ambiguous, so never truncated,
  unsupported, zero-person or failed);
- the page was fetched and has an extractor version;
- its revision was written.

**What can never create one:**

| Case | Why |
|---|---|
| Replay of the same attempt | `already_applied`; the unique key also blocks it |
| Cached output re-applied under a later lease | epoch mismatch |
| Unstamped batch | no epoch |
| Failed request | no page |
| Truncated or ambiguous page | not complete |
| Stale worker | fenced out |

### 23.3 Listing status

Derived at read time by `_listing_statuses`, never from a revision's
observation window.

- **Sightings:** every revision listing the person (their affiliation
  evidence), at its last observation. Presence is genuine for any
  observation of that payload, and later sightings only delay absences.
- **Absence points:** one per qualifying observation of a revision that
  omits the person (their absence row on it). It counts only if read by
  an extractor version that also read one of their sightings on that
  page.
- **Stage 1 rule (unchanged):** `no_longer_listed` needs two absence
  points, at least 24 hours apart, both after the last sighting on the
  same page, on every page that listed them.
- **Mass-disappearance safeguard:** a collapse writes no absence rows, so
  it contributes no points.
- **Purging** the observations removes the points, and the status reverts
  to `listed`. There are no stale transitions.

### 23.4 Verification

- Full suite, Ruff, format check and mypy are green; `alembic check` is
  clean.
- `tests/test_people_page_observations.py` covers:
  - a replay, a truncated scan and an ambiguous scan;
  - failed and partial retries;
  - the same revision in independent runs, and cached output re-applied;
  - a stale worker;
  - the 23-hour versus 24-hour rule;
  - one qualifying scan plus one truncated scan;
  - an extractor-version change, a layout change and a mass disappearance;
  - late-arriving older scans;
  - purge reverting a transition, and overdue reporting;
  - append-only behavior even for the owner;
  - domain and person erasure (no orphans, unrelated companies untouched);
  - suppression between collection and persistence.
- **Roles test:** runtime records observations but cannot UPDATE, DELETE
  or TRUNCATE them, and a mis-granted DELETE is stopped by the guard.
- **Mutation testing:** 12 targeted mutations (8 Python, 4 SQL), all
  killed after two tests were added for the initial survivors (overdue
  reporting, append-only rules).

## 24. G4.5 closure pass (2026-10-21)

### 24.1 Test isolation and the unexplained baseline failure

**What happened.** During Stage 4.5 mutation testing, one run of the
scratch harness stopped with `baseline not green`. It ran straight after a
previous mutation pass that had rebuilt the schema twice. That harness kept
only pytest's exit code, so **which test failed was never recorded**.
Three baseline runs immediately afterwards, with no code change except
wrapping two long lines, all passed.

**Reproduction attempts (none failed):**

- the full suite against a freshly created test database (dropped and
  recreated): 2,342 passed, migrated to head `796520d6c692`;
- leftover rows in every people table and `research_runs` after a full
  run: zero;
- the timing-sensitive orchestration tests, 5 runs idle and 5 under
  artificial CPU load;
- 4 cycles of downgrade, upgrade and the people suite;
- the tracked harness below, run end to end twice.

**Conclusion: not reproduced, and the cause is not established.** Two
candidates fit the evidence; neither is proven:

1. **Timing.** `test_with_every_renewal_disabled_a_maximal_run_still_finishes`
   held a run for about 2.0 s of its 2.5 s timeout, leaving about 0.5 s of
   slack. That is thin on a machine that has just run a heavy pass. It
   now has its own configuration:
   - run timeout 6.0 s plus 1.0 s cancellation allowance, inside a 7.5 s
     lease and claim;
   - heartbeats every 2.5 s;
   - holds of 3.0 s fetching and 1.0 s before persisting.

   Each phase still crosses a heartbeat, so the renewals are still
   exercised, and there is 2 s of slack. Repeated runs pass.
2. **Schema state left behind by a mutation.** The test session runs
   `alembic upgrade head` once. That cannot see a function body an SQL
   mutation replaced in place, because the version table still says head.
   The old harness rebuilt the schema after each SQL mutation and asserted
   that the rebuild succeeded, so a leak is unlikely, but it compared
   nothing. Injecting such a leak by hand (a `people_retention_overdue`
   body that always counts 0) is invisible to `upgrade head`.

**What changed so that a recurrence is diagnosable and cannot leak:**
`scripts/people_mutation_harness.py` (tracked, run by a person, never in
CI). It:

- refuses to start if a killed run left `.mutation-backup/` (now
  gitignored); `--recover` restores the file from it;
- runs `upgrade head`, then rebuilds the people schema from its migrations
  (downgrade to `0e7063f774f7`, then upgrade) and records a fingerprint.
  The fingerprint is a digest of every function, trigger, constraint and
  index in `sourcing`. It reports any drift the rebuild repaired; the
  injected leak above was caught and repaired;
- requires empty people tables before the baseline and after every test
  run;
- writes each file's backup before mutating it, restores it in `finally`
  and verifies the restore by sha256;
- rebuilds after every SQL mutation and re-checks the fingerprint;
- on any stop (baseline red, restore mismatch, drift, leftover rows),
  writes the full pytest output plus diagnostics to `--diagnostics`:
  - the alembic revision;
  - fingerprint drift;
  - leftover row counts;
  - advisory, relation and transaction locks held in the test database;
  - any file still backed up.

**Migration round trip.** `upgrade head`, downgrade and upgrade again were
verified. The fingerprint after every rebuild equals the fingerprint of a
fresh database (`tests/test_people_migration.py` also checks the D20
round trip and that the previous function bodies are restored exactly).

### 24.2 The qualifying-fetch trust boundary

**The path, from the HTTP response to the row:**

1. `FirstPartyPeopleProvider` fetches through `SafeFetcher`, re-validates
   the final URL (`revalidate` issues a `FetchTarget`), decodes the body
   and calls `extract_people(text, page_url=...)`. That yields a
   `PageExtraction`, a plain frozen dataclass.
2. `assemble_batch(pages, ...)` sets `fetched=True` and
   `extractor_version` for **every** `PageExtraction` it is given. Only the
   comment says those came from fetched bodies.
3. `PageObservation` and `PeopleBatch` are public dataclasses. Their
   invariant is only "complete implies fetched and a version".
4. `CompanyPeopleService._collect_under_lease` stamps
   `lease_epoch = lease.epoch` on whatever the provider returned.
5. `apply_people_batch(db, lease=..., batch=...)` records an observation
   when all of these hold:
   - `batch.lease_epoch == lease.epoch`;
   - the page is complete and has `fetched` and a version;
   - its revision was written.

**Can an arbitrary caller manufacture a qualifying observation? Yes.**
Everything step 5 checks is supplied by the caller:

- `fetched=True` is a constructor argument;
- a valid extractor version is a public constant (or whatever version the
  person's sightings used);
- the current lease epoch comes from the `PeopleLease` the caller
  acquired through the public `people_lease.acquire`;
- a revision hash only has to be well-formed.

The lease fence proves *who may write now*, not *what was fetched*.
`tests/test_people_trust_boundary.py` shows this with three strict-xfail
tests, each confirmed to fail on its assertion with `--runxfail`:

| Attempt | Today |
|---|---|
| A forged complete page with `fetched=True`, `v1` and the live epoch | 1 qualifying observation recorded |
| Two forged batches 48 h apart that omit a real person | the person becomes `no_longer_listed` |
| A real batch from an earlier lease, re-stamped with the current epoch | a second observation of the same scan |

The strict mark means that when a fix lands, the tests XPASS and fail the
suite until the marks are removed.

**Current exposure.** The only caller of `apply_people_batch` is
`CompanyPeopleService`, which applies exactly what its provider returned
in the same attempt. There is no job, route or other writer, so nothing
reachable today forges. The gap is that the guarantee rests on that one
call site and two comments, not on anything persistence can check.

### 24.3 Proposal D21: provider-issued fetch receipts

*Approved with refinements and built; section 25 is the contract as
built. It supersedes this proposal where they differ.*

This is a contract change (provider interface, `PageObservation`,
`apply_people_batch`), so it stops here for approval. It needs no new
table and no migration.

1. **An attempt key.** When orchestration acquires a lease, it creates a
   `FetchAttestor` holding a fresh random 32-byte key, plus `run_id` and
   `lease_epoch`. The key exists only in memory for that attempt: it is
   never persisted, logged or reused.
2. **The provider signs only real responses.** `collect(...)` gains an
   `attestor` argument. The provider's run records the final URL of every
   response that came back through `SafeFetcher` in this attempt and passed
   `revalidate`. After assembly, it asks the attestor for a receipt for each
   page whose URL is in that set:

   `HMAC(key, url ‖ revision_hash ‖ extractor_version ‖ run_id ‖ epoch)`

   `assemble_batch` stops setting `fetched`. `PageObservation.fetched` is
   replaced by `receipt: str | None`.
3. **Persistence verifies.** `apply_people_batch` takes the same attestor,
   as a required keyword. It records an observation only for a complete
   page whose receipt verifies (`hmac.compare_digest`) against the lease's
   `run_id` and epoch. A missing or invalid receipt records no observation
   and is counted (`page_observations_unattested`). All other evidence is
   written as today: sightings never needed the receipt.
4. **What this closes:**
   - **Forged batches:** a caller without the attempt's attestor cannot
     produce a receipt.
   - **Re-stamped or cached output:** a receipt binds the run, the epoch
     and a key that no later attempt has.
   - **A forged page in a real batch:** its URL was never fetched, so it
     gets no receipt.

   The three xfail tests become ordinary passing tests.
5. **What remains (stated, not solved):**
   - Code inside the process that holds the attestor can sign anything;
     Python cannot stop deliberate in-process forgery. The receipt makes
     forgery deliberate and local to the provider, not something a new
     caller can do by accident.
   - The runtime database role can `INSERT` into `people_page_observations`
     directly. This is the same power it already has over evidence and
     absences, and is bounded by gate P2 role separation. Optional later
     hardening: move the insert into a definer function that checks the
     lease epoch and run claim against `people_collection_states`. It is
     not required for D21.

### 24.4 Purge verification

All are tested in `tests/test_people_page_observations.py`:

- **A complete purge brings overdue to zero.**
  `test_overdue_reports_aged_observations_until_purged`: the overdue count
  rises by one when an observation ages past 90 days, and is 0 after the
  purge commits.
- **An interrupted purge leaves a detectable overdue count.**
  `test_an_interrupted_purge_leaves_a_detectable_overdue_count`: the purge
  deletes the domain's observations inside its transaction, which then
  rolls back. Afterwards overdue still reports at least 3, and the
  observation rows are exactly as before.
- **An incomplete purge is visible until it finishes.**
  `test_an_incomplete_purge_reports_work_remaining_until_complete`: with
  `limit=1`, the first pass reports `more_remaining` and overdue ≥ 1;
  repeated passes end with `more_remaining` false, overdue 0 and no rows.
- **No transition depends on purged evidence.** `_listing_statuses`
  joins absence rows to their observations, so an absence whose
  observation is gone contributes no point.
  `test_purging_the_observations_reverts_the_transition`: a
  `no_longer_listed` person is `listed` again once the observations are
  purged.

**Operational limitation (accepted, documented).** `PurgeResult` and the
erasure result have no per-table count for `people_page_observations`.
Adding one changes the definer functions' return types, which means
dropping and re-creating them and losing their grants. A purge that
deletes only observations therefore reports `total == 0`. The authoritative
check is `people_retention_overdue()['page_observation']`, which must
reach 0 after a complete purge. Operators and monitoring should alert on
overdue, not on deletion totals. Revisit this if a later migration
re-creates these functions anyway.

### 24.5 Recommendation

- **G4.5 is NO-GO as a full close.** Test isolation (24.1) and purge
  (24.4) are done.
- **The trust boundary is not enforceable today** (24.2). Either:
  - approve D21, built as a narrow Stage 4.6 before Stage 5; or
  - explicitly accept the residual: a single trusted call site, and
    Stage 5 must not add another caller of `apply_people_batch`.

  Recommended: D21.

## 25. D21 - attested page observations (as built)

D21 was approved with refinements and implemented as a narrow G4.5
correction. There is no migration, table, API, job, setting or flag.

### 25.1 The contract change

- `PageObservation.fetched` is gone. It was a constructor argument
  anyone could set.
- `PeopleBatch.lease_epoch` is gone. It was a stamp any caller could
  rewrite.
- `PageObservation.attestation` is new: an opaque `PageAttestation`.
  - Only a complete page may carry one.
  - It has `repr=False, compare=False`.
- `apply_people_batch` takes `attestor: ObservationAttestor | None` as a
  required keyword. With `None`, everything else is written as before,
  but no qualifying observation is recorded.
- `PeopleApplyReport.page_observations_unattested` is new. It counts
  complete pages that recorded no observation because their attestation
  was missing or did not verify.
- `FirstPartyPeopleProvider.collect` takes an optional `attestor`. Without
  one, nothing is attested.
- Sightings, evidence, absences rows, suppression, quarantine and the
  lease fence are unchanged. Only the D20 observation row is gated, and
  only observations turn absences into listing transitions (section 23.3).

### 25.2 The attestor (`app/domain/people_attestation.py`)

**Lifetime.** Orchestration opens one `ObservationAttestor` per collection
attempt, with `open_attempt_attestor(AttemptIdentity(run_id,
claim_attempt, lease_epoch))`, right after the fenced lease is acquired.
It closes it in a `finally` when the attempt ends: success, failure,
lease loss or cancellation. Closing:
- wipes the key and the fetch tables;
- after that, the attestor neither signs nor verifies.

**The key.**
- A fresh `secrets.token_bytes(32)` master per attempt, in process
  memory only.
- The working key is `HMAC(master, enc(scheme, "key", purpose))`; the
  master is not kept.
- Purpose separation: there is one purpose today, `page_observation`. It
  is part of both the key derivation and every message.

**Fetch identity.** `record_fetch(url)` returns a `FetchRecord` with a
random 128-bit `fetch_id`. The attestor remembers `fetch_id → url`. Every
call is a new identity.

**Signing.** `attest(fetch, url, revision_hash, extractor_version)`
refuses (raises `AttestationError`):
- a fetch this attestor did not record;
- a fetch of a different URL;
- a fetch that is already attested;
- any request once the attestor is closed.

The tag is:

`HMAC-SHA256(key, enc(scheme, purpose, url, revision_hash,
extractor_version, run_id, claim_attempt, lease_epoch, fetch_id))`

`enc` is canonical: each field is UTF-8 with a 4-byte big-endian length
prefix, in a fixed order. No field boundary is ambiguous.

**Verification.** `verify(attestation, url, revision_hash,
extractor_version)` returns `True` only when all of these hold:
- the attestor is open;
- the fetch id is one it recorded, for this same URL;
- the fetch id has not already been verified;
- the tag matches, compared with `hmac.compare_digest`.

A successful verification consumes the fetch id.

**Hygiene.**
- The `repr`s are redacted: attestations show `<redacted>`, and the
  attestor shows only its identity.
- Attestors, fetch records and attestations refuse `pickle`, `copy` and
  `deepcopy`.
- Nothing is a database column, a log field or a statistic.

### 25.3 Trust boundaries, exactly

| Step | Where | What it trusts | What it refuses |
|---|---|---|---|
| Open (mint capability) | `CompanyPeopleService._collect`, after claim + lease | its own claim and lease | - |
| Record fetch | `_Run._read`, after a 2xx first-party response whose final URL re-validates, robots and directives pass, and `extract_people` returns | the `SafeFetcher` response it just received | a page it did not fetch is never recorded |
| Attest | `_Run._attested`, after assembly | assembly's per-page state | anything not `CONFIDENT` after the ambiguity downgrade: truncated, unsupported layout, zero people, ambiguous. Also failed pages (never extracted) and pages with no recorded fetch |
| Verify | `_record_page_observations` inside the fenced `apply_people_batch` transaction, after suppression and lease checks | nothing the caller says | see below |

**Persistence records an observation for a page only if:**
1. the page is complete, has an extractor version, and its revision was
   written in this transaction;
2. an attestor was supplied, and it is open;
3. its `run_id` and `lease_epoch` are this lease's;
4. its `claim_attempt` equals the run's live claim. The run row is read
   `FOR SHARE`, with `status = 'running'` and `claim_expires_at > now()`,
   so a takeover cannot commit underneath;
5. `attestor.verify(...)` passes for this page's URL, revision and
   extractor version.

The unique `(revision_id, people_run_id, lease_epoch)` key and the
attempt-row idempotency still apply.

**What a caller can and cannot do:**
- **Constructing a batch** gives no attestation that verifies.
- **Acquiring a lease** gives no attestor.
- **Attestor with a different identity:** opening one (a deliberate call
  to the restricted function) for a different run, attempt or epoch is
  refused by checks 3 and 4.
- **Cross-attempt:** an attestation from another attempt, even the same
  run's earlier one, still open, fails checks 3–5.
- **Moved attestation:** moving an attestation to another page, or
  changing the URL, revision or version, fails check 5.
- **Replayed attestation:** a replay fails because the fetch id is
  consumed, and also on the unique key.
- **Writing a different revision or page:** no attestation authorizes
  this. An observation row is written only for the revision of the exact
  page whose attestation verified.

**Pinned call sites.** `tests/test_people_attestation.py` walks the AST of
`app/` and asserts:
- `open_attempt_attestor` is called only in
  `app/services/company_people.py`;
- `ObservationAttestor(...)` is called only in its own module (the
  constructor also refuses anything without the private issuer
  sentinel);
- `record_fetch` and `attest` are called only in
  `app/services/first_party_people.py`;
- `attestor.verify` is called only in `app/db/people_ingest.py`.

A new caller is therefore a reviewed change to a pinned test, not an
accident.

### 25.4 What this guarantees, and what it does not

**Guaranteed.** A malformed, forged, replayed, re-stamped, cross-run,
cross-attempt or cross-epoch batch that enters the supported persistence
API records no qualifying observation. It therefore cannot cause a
`no_longer_listed` transition.

**Not guaranteed:**
- **Code inside the process.** This is not protection against code
  running inside the application process. Anything that holds an
  attestor, or calls the restricted opener deliberately, can sign
  anything. Python has no in-process isolation; the boundary is
  capability possession plus the pinned call sites above.
- **Direct SQL.** The runtime role has `INSERT` on
  `people_page_observations` (and `INSERT/UPDATE` on the other
  observation tables). A compromised runtime credential can write rows
  directly. The row guards stop it changing or deleting observations, not
  adding them.
- **Production controls still required.** These remain necessary and are
  unchanged:
  - gate P2 role separation (the runtime role is DML-only and separate
    from the owner, with no `EXECUTE` on the definer functions);
  - A-03 service-to-service authentication before any route exists;
  - private networking;
  - credential handling and audit of who can deploy code.
- **Fetch to parse.** The revision hash is derived from the extracted
  listing content (`app/people/extract.py`), not from raw response bytes.
  The attestation proves that "this attempt fetched this URL, and the
  trusted pipeline parsed it into this revision". It does not prove
  anything stronger about the parser.

### 25.5 Tests

- **`tests/test_people_attestation.py`** (pure):
  - an attestation verifies once, for exactly its page;
  - a changed URL, revision or extractor version is refused;
  - a flipped tag or another real fetch id is refused;
  - no other attestor verifies it: same identity with a fresh key, or
    another run, attempt or epoch;
  - one page's attestation never authorizes another;
  - only a recorded fetch of the same page is attested, and only once;
  - a closed attestor neither signs nor verifies, and forgets its key;
  - attestors and attestations can't be built (private constructor),
    copied, pickled or shown;
  - the pinned call sites.
- **`tests/test_people_trust_boundary.py`** (Postgres, mock transport):
  - **the three former strict xfails, now ordinary passing tests:**
    - a forged batch records no observation;
    - two forged batches do not retire a real person;
    - a real batch re-stamped under a later lease, with that lease's
      attestor or with the original still-open one, is not a fresh scan;
  - the provider attests only confident pages it fetched. Truncated,
    ambiguous, unsupported-layout, partial-run failed pages and failed
    runs carry none, and neither does a collection with no attestor;
  - a genuine qualifying fetch is accepted;
  - an attestor for another run, claim attempt or epoch, or a closed one,
    is refused even with correctly signed pages;
  - a superseded claim attempt is refused;
  - swapped attestations between two pages are refused, and so is a
    changed extractor version;
  - a replayed receipt creates no second observation;
  - **cancellation:** the attestor is closed, and the cancelled attempt's
    own batch, applied under its still-valid lease and live claim,
    records nothing;
  - **stale-lease takeover:** the old attempt's batch, applied under the
    new lease with either attestor, records nothing, and the stale worker
    is fenced out (`lease_lost`);
  - **secrecy:** the key, tags and fetch ids (hex and base64) never appear
    in the logs (DEBUG), the outcome, the batch or report `repr`s, or a
    JSON dump of all 14 people tables;
  - D20 is unchanged: two genuine scans 24 hours apart still retire a
    person.
- **Existing suites** use the real provider path: the D20 suite, the
  absence audit and orchestration.
  - Synthetic batches are attested through the harness's
    `attest_as_provider`, a test stand-in for the provider.
  - Harness leases now come from a real claim.
  - The runtime-role ingest test verifies through `FOR SHARE` on
    `people_runs` as the DML-only role and records one observation.

### 25.6 Verification

- **Suite:** a freshly recreated test database, full suite 2,375 passed.
  The three former strict xfails are now ordinary passing tests.
- **Checks:** Ruff, format check, mypy and `alembic check` are clean
  (head `796520d6c692`; no migration).
- **Mutation testing** (`scripts/people_mutation_harness.py`, 22 targeted
  mutations across the attestor, provider, persistence and
  orchestration). The first pass killed 16. Two survivors were real test
  gaps, both now closed by new tests and killed on rerun:
  - nothing checked that a finished run is refused;
  - nothing checked that the tag itself binds the URL and identity fields.

  Three equivalent mutants remain. Each removes a check that a second
  check on the same path enforces:
  - `verify`'s closed check: `close()` also clears the fetch table;
  - persistence's closed check: `verify` also refuses;
  - the provider's `CONFIDENT` check: assembly marks a page complete only
    when it is `CONFIDENT`.

  They are kept as defense in depth. The harness reported no schema drift,
  no leftover rows, and every file restored by sha256.

## 26. Stage 5 - configuration, worker, dispatcher and API (as built, awaiting G5)

### 26.1 Pre-implementation audit

- **A-03 is absent.** There is no JWT library, token verifier, key set,
  issuer or auth middleware anywhere in `app/`, and CLAUDE.md's "Security
  boundary" says the broker does not exist in the platform. Nothing can
  be reused.
- **Architecture mismatches**, resolved conservatively and recorded here
  for G5:
  1. **D17's local bypass is not built (proposed D22).** Sections 11.1
     and 22.3 described `PEOPLE_ALLOW_UNAUTHENTICATED_LOCAL` (corrected
     since), a
     deployment-settable flag. The Stage 5 instruction forbids any
     env-enabled bypass. There is no bypass at all. Tests inject a
     test-only authenticator through FastAPI dependency overrides
     (`tests/service_auth_helpers.py`), which no setting can reach.
  2. **Routes are always mounted** (11.1 point 3 said "only when a flag
     is on"). The contract is "503 without A-03", and an unmounted route
     would answer 404. A public probe now sees the refusal (gate P4).
  3. **`include_not_current` is dropped.** Reads serve only current
     observations: no stale, superseded or no-longer-listed rows.
  4. **`request_id` idempotency is per calling service.** It is stored
     as `<service>/<request_id>`, so services cannot collide with or read
     each other's runs. The row also records which service asked, for
     audit, with no migration.
  5. **Run status** requires the `people:collect` scope and the collection
     flags.
  6. **Not built in this stage:** the erase and purge CLI scripts listed
     in section 17's Stage 5 row. The definer functions and their Python
     wrappers (`app/db/people_privacy.py`) exist. Deferred for a decision.
- **Deployment:** unchanged. The container binds `0.0.0.0`, and no repo
  shows private networking (gate P4).

### 26.2 Configuration (`app/core/settings.py`, `app/services/people_config.py`)

- `PEOPLE_COLLECTION_ENABLED`, `PEOPLE_PROVIDER_FIRST_PARTY_ENABLED` and
  `PEOPLE_READ_ENABLED` are all `false`. No other flag implies them.
- `PEOPLE_SUPPRESSION_KEYS` is a `SecretStr`.
- `PEOPLE_COLLECT_CALLERS` and `PEOPLE_READ_CALLERS` are empty: nobody is
  authorized.
- Quotas: 10 run requests per hour, 60 status and 30 read requests per
  minute, per service. `PEOPLE_MAX_LIVE_RUNS` is 2. All have upper
  bounds.
- **The process refuses to start** (`PeopleSettingsError`, deliberately
  not a pydantic `ValueError`, whose `errors()` carries the whole input,
  keyring included):
  - when a people flag is on and `ENV` was not set explicitly;
  - when a flag is on with no keyring;
  - when any keyring is set but malformed, short, duplicated, has no
    active or several active versions, or is a rollback (even with every
    flag off).

  Messages carry a code, never a value.
- **At run and read time,** the keyring is re-read and must cover every
  version in the ledger (`require_versions`), or the run fails with
  `suppression_unavailable` and reads return 503.

### 26.3 Authentication (`app/core/service_auth.py`)

- `get_service_auth()` returns `None`. It reads no setting and no
  environment, and a test pins that.
- Every route depends on `require_service_caller(scope, allow-list)`. In
  order:
  1. no binding: 503 `service_auth_unavailable`, before any header,
     flag, quota or database access;
  2. a bearer token (one header, strict syntax), or 401;
  3. the verifier checks the signature (an exception from the verifier
     is a 503, never logged with its text);
  4. `authorize_claims`:
     - issuer, audience `inroad-sourcing`, `exp`/`nbf`/`iat` with 30 s
       leeway, at most 15 min lifetime, and a well-formed service name,
       or 401;
     - caller on the scope's allow-list, then the route scope
       (`people:collect` or `people:read`), or 403.
- The JSON body is parsed after authentication, so a malformed
  unauthenticated request still gets the auth refusal.
- The access log records `service_caller` once authenticated.
- **Wiring A-03** means implementing `ServiceTokenVerifier` and returning
  a binding. Nothing else changes.

### 26.4 Flags, quota and capacity

- Flags are checked only after authentication, and only ever refuse:
  - `people_collection_disabled` and `no_people_providers_enabled` on
    create and status;
  - `people_read_disabled` on reads.
- **Quotas** (`app/core/caller_quota.py`) are keyed by authenticated
  service and bucket, with one atomic Lua `INCR`/`PEXPIRE` per request.
  - Over the limit: 429 `quota_exceeded` with `retry_after_seconds`.
  - Redis missing, slow, erroring or replying oddly: 503
    `quota_unavailable`, and nothing is created.
- **Capacity:** the dispatcher counts pending and live-running runs under
  an advisory lock. A new run over the cap gets 429
  `people_capacity_exhausted`.

### 26.5 Worker and dispatcher

- **`dispatch_people_run`** (`app/services/people_dispatch.py`) creates a
  run for the authenticated route. `create_inline_run`, in the same file, creates
  the run for a collection that the customer search runs itself, in its own
  process, without queueing it. Nothing else creates a run.
  - Order: idempotent lookup, domain-suppression refusal (409), capacity,
    insert.
  - It enqueues `collect_company_people(run_id)` with job id
    `people-run:<id>`. The payload is the run id only.
  - A failed enqueue marks the run `dispatch_failed`.
- **`collect_company_people`** (`app/jobs/collect_company_people.py`):
  1. Flags are read when it runs. If off, the run is claimed and failed
     (`collection_disabled` / `no_providers_enabled`) before a provider
     exists.
  2. An absent or refused keyring fails the run with
     `suppression_unavailable`.
  3. Otherwise it calls `CompanyPeopleService.run`, unchanged.

  arq gets `max_tries=1` and a 180 s timeout, above the service's
  120 + 30 s. Retries belong to the run's claim (3 attempts). No handler
  turns a failure into a retry or a success.
- **`recover_people_runs`** runs every 5 minutes.
  - It returns immediately, with no database access, unless collection
    is enabled and the keyring parses.
  - Otherwise it abandons exhausted runs and re-enqueues existing stale
    ones (`people-recover:<id>:<tick>`). It never creates a run.

### 26.6 Responses

- **Run status** carries id, the caller's request_id, domain, states,
  attempt, times and a fixed error code and message. No personal data.
  Another service's run is 404.
- **Reads** (`GET /v1/company-people?domain=&limit=1..50&cursor=`):
  1. Suppression comes first: the keyring must cover the ledger, or 503.
     A suppressed domain is 409.
  2. Every person is HMAC-checked against person, any-domain, email and
     profile suppressions under every retained version, using every
     channel within retention, not just current ones. Company channels
     are checked against email and profile suppressions. A match drops
     the whole subject.
  3. Then only listed people, current affiliations, current
     non-superseded roles and current channels are served. Every query is
     cut off at the currency window, which never exceeds retention.
  4. Evidence is at most 2 excerpts per target, each ≤ 300 characters,
     newest first, with page URL, observation time and method.
- Response models forbid extra fields. They have no field for keys,
  hashes, HMACs, versions, attestations, HTML, biographies or vendors.
  `verification` can only be `unverified`; `origin` only a page origin.
- There is no search by name, email or profile, no export and no delete.

### 26.7 Verification

- **Full suite:** 2,555 passed (Postgres and Redis integration). Ruff,
  format check and mypy are clean. `alembic check` is clean against the
  migrated test database (head `796520d6c692`; no migration). The local
  dev database is not at head; it was left untouched.
- **New tests:**
  - `test_people_settings.py`;
  - `test_service_auth.py`;
  - `test_caller_quota.py` (real Redis);
  - `test_people_api.py`, covering:
    - every flag combination × loopback, IPv6 loopback and public peers ×
      forwarded headers without A-03;
    - every `ENV`;
    - token, caller and scope failures, flags only after authentication,
      quotas, dispatch, status privacy, read suppression, currency,
      retention and pagination;
  - `test_people_jobs.py`: disabled states, the keyring, cancellation,
    worker death, attempt exhaustion, a stale lease, erasure racing
    dispatch and collection, the sweep, and concurrent dispatch.
- **Changed tests:**
  - the people boundary allow-list gains the Stage 5 modules;
  - PR #7's worker-registration test now expects the people sweep beside
    the signal sweep.
- **Mutation testing:** `scripts/people_mutation_harness.py`, 47 targeted
  mutations. The harness now also runs `test_service_auth.py` and
  `test_caller_quota.py`. 45 were killed on the first pass.
  - One survivor was a real gap: with no cutoff on the people page query,
    a page could be spent on people with only expired observations. A
    test now covers it, and the rerun killed it.
  - One is equivalent: removing the read path's explicit listing check
    changes nothing, because `assess_affiliation` already makes an
    unlisted person's affiliations not current. It is kept as defense in
    depth.
  - **Two harness stops** were test hygiene, not code: a mutant that let a
    request through created runs for domains the people fixture did not
    clean up. Both mutants were killed. Every route test now uses a
    cleaned domain.
  - The harness reported no schema drift and every file restored by
    sha256.

### 26.8 Remaining gates

Unchanged by Stage 5:

- **P1-P3 and P5-P10** as in section 16.
- **P4 remains open.** It needs:
  - A-03 wired into `get_service_auth`;
  - private deployment or an ingress allow-list;
  - a recorded failing public probe.

  The per-caller quota is built; that alone does not close P4.
- **A G5 decision is needed** on D22 (no local bypass, superseding D17's
  flag) and on the erase/purge CLI scripts.
