# Free and open-data cron jobs

What each cron does, why it is useful, where its data goes, and how it stays
inside every platform's limits. Checked against the sources review
("Founder, people and company sources", December 2026) and run live against a
local database on 2026-12-10.

Every cron here is **off by default**: set its flag in `.env` to turn it on.
The flag is re-read on every run, so turning it off stops the next run
without a deploy.

---

## 1. How limits are respected

No platform's allowance can be crossed, and no request fails because one was
used up.

| Kind of limit | Where it lives | How it is enforced |
|---|---|---|
| Per day / week / month / one-time total | `OpenSource.quotas`, or `QUOTAS` in a job | `sourcing.api_quota_usage` counts every request **before** it is sent: one atomic upsert per rule, guarded by `used + 1 <= limit`. When any rule is used up the run stops cleanly (`quota_exhausted` in the log); the next window starts fresh. Tested with 20 parallel workers against a limit of 5: exactly 5 got through. |
| Per minute / second | `OpenSource.min_interval_seconds` | A fixed gap between requests (e.g. INSEE 30/min becomes 2.2 s). |
| Polite crawling | `robots.txt` and the site's terms | One fixed host per source (`allowed_hosts`), robots-allowed paths only, crawl-delay honoured (Entrepreneur First: 10 s). |

The schedule also keeps runs well under each limit: a source with a 4-a-day
allowance (Remotive) runs once a day.

---

## 2. New-company lead crons (inroad-sourcing)

Each writes rows to `sourcing.register_discoveries` (`source`, `external_id`,
`company_name`, `country`, `region`, `industry_hint`, `raw_data`, `domain`).
Repeats are skipped (`ON CONFLICT (source, external_id) DO NOTHING`); a
second run adds nothing it already has. `domain` is filled only when the
source itself publishes the website: never guessed from a name.

Times are in the worker's timezone. "Live" is the number of leads stored in
the local test run.

### Company registers

| Cron (flag `<SOURCE>_INTAKE_ENABLED`) | When | Source, licence | Limit handling | Stores | Benefit | Live |
|---|---|---|---|---|---|---|
| `norway_brreg` | Wed 02:10 | data.brreg.no, NLOD | 1 s gap | new IT companies (last 14 days), **website** when registered | the only register that gives websites | 160 |
| `finland_prh` | Wed 02:40 | avoindata.prh.fi, CC BY | 1 s gap | new IT companies, website | young Nordic tech firms | 203 |
| `czech_ares` | monthly, day 7 | ares.gov.cz | 1 s gap; each word stays under ARES's 1,000-result cap | tech-named Czech companies | Central Europe coverage | 1,757 |
| `estonia_ariregister` | monthly, day 8 | Estonian register, CC BY | one 19 MB file | tech-named companies registered in the last year | many foreign startups register here | 1,230 |
| `france_sirene` | Tue 02:10 | **INSEE API (key)**, Licence Ouverte | 2.2 s gap (30/min) | new IT companies (last 14 days), no sole traders | France, official source | 526 |
| `israel_companies` | Tue 02:40 | data.gov.il | 1 s gap | new tech companies | Israel. **Keep off**: robots.txt says `Disallow: /api/` | not run |
| `gleif_lei` | daily 01:50 | GLEIF, CC0 | 1.1 s gap (60/min) | new LEIs with tech names | a new LEI is an early sign of a new business | 36 |

### Funding, grants and contracts

| Cron | When | Source, licence | Limit handling | Stores | Benefit | Live |
|---|---|---|---|---|---|---|
| `eu_cordis` | monthly, day 9 | CORDIS, CC BY | one 38 MB file | EU-funded SMEs, **website**, EU grant total | funded companies hire | 10,849 |
| `eic_accelerator` | monthly, day 10 | CORDIS, CC BY | one file | EIC Accelerator winners and grants | curated funded deep tech | 776 |
| `nih_reporter` | Thu 02:40 | NIH, public domain | 1.1 s gap (1/s) | biotech small-business awardees | biotech hiring | 279 |
| `innovate_uk` | Tue 00:40 | UKRI GtR, OGL | 1 s gap | UK companies on Innovate UK grants | funded UK firms | 387 |
| `us_usaspending` | Thu 02:10 | USAspending, public domain | 1 s gap | recent US federal IT-contract winners | proven, paying businesses | 586 |
| `eu_ted` | Fri 02:40 | EU TED, open data | 1 s gap | EU IT-contract winners | proven, paying businesses | 1,186 |
| `fda_510k` | Fri 02:10 | openFDA, CC0 | **900/day quota** (keyless 1,000/day) | medical-device clearance holders | medtech companies | 10 |
| `clinicaltrials` | daily 02:25 | ClinicalTrials.gov, public domain | 1.3 s gap (~50/min) | industry sponsors of new trials | biotech before it announces | 141 |

### Tech platforms and founders

| Cron | When | Source, licence | Limit handling | Stores | Benefit | Live |
|---|---|---|---|---|---|---|
| `wikidata_founders` | Sat 01:10 | Wikidata (QLever), CC0 | one query | companies founded in the last 8 years with **website, founder and CEO names** | founder names from a clean licence | 2,888 |
| `ef_portfolio` | Sun 01:10 | Entrepreneur First portfolio page | **10 s crawl delay**, one page | companies with founder names and roles | founders with titles (CEO, CTO) | 48 |
| `itunes_apps` | Sat 02:10 | iTunes Search API | 3.2 s gap (~20/min) | app publishers with a **website** | new consumer and B2B apps | 183 |
| `npm_packages` | Tue 01:40 | npm registry | 1 s gap | package publishers with a **company website** | developer-tool companies | 2,203 |
| `pypi_packages` | daily 07:40 | ecosyste.ms, CC BY-SA (attribution) | 1 s gap (far under 5,000/h) | new PyPI publishers with a **company website** | new AI and dev-tool companies | 296 |
| `crates_io` | daily 09:10 | crates.io | 1.1 s gap (1/s policy) | new crates with a **company homepage** | Rust companies | 41 |
| `rubygems` | daily 09:40 | RubyGems | 100/day quota | new gems with a **company homepage** | Ruby companies | 17 |
| `ats_board_list` | Tue 01:10 | ats-scrapers list, MIT / CC0 | one file per ATS | 13,728 Greenhouse/Lever/Ashby boards | companies with live job boards | 13,728 |
| `whoisds_domains` | daily 07:10 | WhoisDS free daily list | one file | new .ai/.io/.app/.dev/.tech brand domains | products before launch | 1,087 |
| `remotive_jobs` | daily 08:10 | Remotive API | **4/day quota** (their terms) | companies hiring remotely, job URLs kept for attribution | hiring now | 12 |
| `remoteok_jobs` | daily 08:40 | Remote OK API | 24/day quota | companies hiring remotely, job URLs kept for attribution | hiring now | 68 |
| `jobboard_deutschland` | daily 11:10 | jobboard-deutschland.de category pages (direct, plain HTML; robots blocks only `/stellenanzeigen/`, not used) | **60/day quota**, 3 s gap, 33 pages | employers hiring in Germany: name, city, category, up to 10 job titles; job texts are not kept | German employers hiring now | 136 |
| `workinluxembourg-jobs` (`WORKINLUXEMBOURG_JOBS_ENABLED`) | hourly at :40, **only reads on when there are new offers** | jobs.workinluxembourg.com (ADEM), a JavaScript app **rendered through Olostep** (needs `OLOSTEP_API_KEY`, paid plan) | renders page 1 (newest offers) and compares each offer with those already seen (Redis set). Nothing new: stops after 1 render. New offers: reads the next pages until one has nothing new, at most 10 pages. No daily cap | employers hiring in Luxembourg: name, job titles, contract type | Luxembourg employers hiring now | 23 |

### Free job feeds (employers hiring now)

All no key, robots.txt allows the feed URL (checked 2026-12-12), one run a
day each. One lead per employer; job texts are not kept, only titles and the
job URL (for attribution). Flag: `<SOURCE>_INTAKE_ENABLED`.

| Cron | When | Source | Limit handling | Stores | Live |
|---|---|---|---|---|---|
| `jobtech_se` | daily 12:10 | Sweden JobTech API (Arbetsförmedlingen), CC0 | 20 pages of 100 (last 24 h), 1 s gap, 100/day quota | employer, **website**, org number, town, job titles | 777 (473 with website) |
| `weworkremotely` | daily 12:30 | We Work Remotely RSS (100 newest) | 1 request, 24/day quota | employer, **website**, headquarters, job titles | 74 (38 with website) |
| `himalayas` | daily 12:50 | Himalayas jobs API | 25 pages of 20 (newest 500), 1 s gap, 100/day quota | employer, company slug, job titles, locations | 531 |
| `jobicy` | daily 13:10 | Jobicy API (credit Jobicy with a link) | 1 request of 100, 24/day quota | employer, job titles, region, industry | 49 |
| `workingnomads` | daily 13:30 | Working Nomads JSON | 1 request, 24/day quota | employer, job titles, category | 10 |
| `myjobmag` | daily 13:50 | MyJobMag XML (Nigeria) | 1 request, 24/day quota; only "Jobs at <Employer>" items | employer, industry | 27 |
| `nodesk` | daily 14:10 | NoDesk RSS (10 newest) | 1 request, 24/day quota | employer, job titles | 7 |
| `landingjobs` | daily 14:30 | Landing.jobs Atom feed (not well-formed XML; read with fixed patterns) | 1 request, 24/day quota | employer, location, contract, job titles | 13 |

Not built: Authentic Jobs (its feed is blog posts) and Jobspresso (its job
feed needs a query URL that robots.txt disallows).

Remotive and Remote OK terms ask for a link back and naming them as the
source, and Remotive forbids showing its jobs to collect signups. These are
used only as internal company leads; the job URL and source name are kept in
`raw_data` for attribution if a listing is ever shown.

---

## 3. Lead-enrichment crons (inroad-sourcing)

These add facts to leads already stored. Each marks a lead once tried, so a
lead that keeps failing never blocks the rest.

| Cron (flag) | When | What it adds | Limit handling | Live |
|---|---|---|---|---|
| `yc-founders` (`YC_FOUNDERS_ENABLED`) | daily 10:10 | YC leads: founder names and titles, year founded, company LinkedIn page | **150 pages/day quota**, 2 s gap; robots allows `/companies/<slug>` | 150 read, 147 with founders; a second run the same day made 0 requests |
| `rdap-domain-age` (`RDAP_DOMAIN_AGE_ENABLED`) | daily 10:40 | domain registration and expiry date, registrar (never contacts) | **300/day quota**, 1 s gap; free, no key | 249 checked, 195 dated |
| `whois-domain-age` (`WHOIS_DOMAIN_AGE_ENABLED`) | Wed 01:20 | the same, for domains RDAP could not answer | **480 total** (of 500 free WhoisFreaks credits), max 10 a week, live credit check | 3 dated |
| `hn-hiring-contacts` (`HN_HIRING_CONTACTS_ENABLED`) | daily 11:10 | company hiring inboxes (jobs@, careers@, `jobs [at] acme [dot] com`) on the company's own domain, from resolved HN "Who is hiring" posts | 500/day quota, 0.5 s gap | 97 hiring companies, 14 with an inbox (e.g. careers@affitor.com) |

Domain age feeds the noise filter's "at least two years of history" check.
RDAP runs first and is free; WhoisFreaks only fills the gaps.

---

## 4. Not built, and why

| Tool | Reason |
|---|---|
| Email finders and verifiers (Prospeo, Datagma, Coresignal, Lusha, ZeroBounce, Reoon, …) | need an API key, and contact enrichment is inroad-api's, not a sourcing cron |
| ContactOut | the key returns only a sample response; full access needs a sales call |
| PyPI / npm maintainer emails, named emails in HN posts | personal data; personal contacts belong to the people pipeline, which honours erasure and suppression. Only company inboxes are stored |
| GitHub profile and commit emails | GitHub's terms forbid using them for recruiting or job boards |
| Google Play developer emails | automated collection is high risk; shared inbox anyway |
| Chrome Web Store, Shopify contact pages, Calendly / Cal.com / Linktree | no API; a shop inbox or a booking link, not a contact |
| security.txt, WHOIS owner, DMARC | wrong purpose or no contact value |
| Docker Hub, Hugging Face, Maven | website at best; Hugging Face authors are mostly individuals (about 10% have a site) |
| Product Hunt | commercial use needs their written permission |
| Arbeitnow | its terms ask commercial users to pay a monthly fee |
| Blume Ventures Discovery | the company list is loaded by JavaScript; no names in the page |
| Speedinvest | founder names appear only in image file names |
| First Round Capital | robots.txt blocks automated crawlers; manual use only |
| Failory lists, Wikipedia unicorn list | about a year old and famous-company biased; Wikidata covers the same founders with a clean licence |
| Startup India, Enterprise Ireland, Kaggle lists | licence not stated, or a one-off manual download rather than a feed |
| Antler, Alchemist, Plug and Play, T-Hub, HF YC_Founders | too little data to identify anyone |
| YC Work at a Startup | needs sign-in |
| Wellfound, F6S, Crunchbase copies, Indie Hackers, Starter Story, a16z speedrun, HF "tracki-startups" | terms forbid scraping, licensed data, robots-blocked, no founder names, or fake profiles |
| CertStream | the public feed has been frozen since October 2025 |
| USPTO, Zefix, Japan corporate API, India MCA, SAM.gov, PatentsView, EPO OPS, KIPRIS, Censys, SecurityTrails | need a key or an account |
| EPO Deep Tech Finder | no API or reuse licence; its data comes from Dealroom |
| Reacher, AfterShip, truemail | email verification, not a company source; needs outgoing port 25 |

---

## 5. Testing

Unit and database tests (no network):

```
cd inroad-sourcing && uv run pytest tests/test_api_quota.py tests/test_people_sources.py \
  tests/test_open_source_intakes.py tests/test_open_sources_*.py tests/test_whois_domain_age.py
```

Live check of any source against the real site, storing into memory only:

```
cd inroad-sourcing && uv run python scripts/probe_open_sources.py wikidata_founders remotive_jobs
```

Run a cron for real: set its flag in `.env` and start the worker
(`uv run arq app.jobs.worker.WorkerSettings`), then look at
`sourcing.register_discoveries` and `sourcing.api_quota_usage`.
