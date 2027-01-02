# Founder finding customers (sourcing side)

A founder describes a product. This pipeline finds its competitors and who funded them, then the
companies, local places, communities and people who could buy it, reads them,
and keeps the ones that fit. `introlee-api` starts a search and collects the
result; its half is `introlee-api/app/pipelines/founder_customers/`.

## The steps

They run in the order listed in `core/steps.py`, with one overlap: step 4 starts
together with step 3 (`core/runner.py`), because most of its searches need only the
plan. Each part waits for the competitors only where it reads them
(`state.known_competitors()`, or `context.competitors()` in a company source):

| Waits for the competitors | Starts right after the plan |
|---|---|
| Competitors' customer pages (4.1); then the one call that reads them with the web results | Web search results for company types (4.2), once step 3's searches are answered |
| Job boards (company discovery leaves out the competitors' websites) | GitHub |
| Saved data (job and HN posts that name a competitor) | Reading places from Overture Maps (the competitor names only filter the result) |
| Investors (4d) | Groups and people (4c), once step 3's searches are answered |

Step 4's own web searches (4.2 and 4c) also wait until step 3's competitor
searches are answered (`state.web_turn()`, or `context.web_turn()` in a company
source), so at the shared Olostep limit the competitor searches always get their
turns first and are never refused for a customer search. Everything else in step 4
(saved data, GitHub, Overture Maps) starts right away, and the competitor step's
model call still runs while step 4 searches. Step 3 lets them go however it ends:
reused, without web search, or failing.

Results do not depend on which part ends first: sources keep their listed order, and
the competitor step's note and timing keep their place before step 4's.

| Step | What it does | Folder | Model calls |
|---|---|---|---|
| 1. Save and start | Takes the brief, saves the search, queues the job | `api/`, `jobs/find_customers.py` | 0 |
| 2. Plan | Writes the words to search for | `steps/plan/` | 1 |
| 3. Competitors | Searches the web, keeps up to 10 | `steps/competitors/` | 1 (0 on a repeat search) |
| 4. Gather | Runs 4a, 4b, 4c and 4d at the same time, starting with step 3 | `steps/gather/` | |
| 4a. Companies | Seven searches that only collect (the plan turns each on or off): competitors' customers, web search, job boards, saved data, GitHub (together with places and communities) | `steps/companies/` | 1 (names, shared by 4.1 and 4.2) |
| 4b. Places, and companies of a trade | Overture Maps, one saved copy per city. When the map is off or gives no place, up to 3 web searches (`max_place_web_searches`) | `steps/places/` | 0 (1 when the web is used) |
| 4c. Groups and people | Communities, web search | `steps/groups/` | 1 |
| 4d. Investors | Who funded the top 6 competitors: one funding news search each, plus our own investor portfolio lists. An investor is kept only when a result names it word for word | `steps/investors/` | 1 |
| 5. One list | Removes customers the founder already has from earlier searches (`brief.already_found`: websites, and names for places and communities) or that the founder's own site names (a customer story there), merges repeats, removes mistakes, finds missing websites (never guessed), merges the same site, keeps up to 60 companies. Searches take turns so one cannot fill the list | `steps/one_list/` | 0 |
| 6. Research and decide | Reads every site and its people at the same time, then one call decides about all of them (two when over 60) | `steps/research/` | 1 or 2 |
| 7. Ways to reach them | Contact page, join link, profile or phone, from pages step 6 read | `steps/contacts/` | 0 |

Naming a person is the second half of step 7 and lives in `introlee-api`
(`services/buyers.py` there). Step 8, their email address, is there too (`services/emails.py`).

## A repeat search

When a founder searches again for the same product, step 3 reads the
competitors back from the latest earlier search instead of searching the web
for them again (`core/reuse.py`, read by `steps/plan/earlier.py`). It still
reports started and done, and takes about 0 ms. Step 2 always makes a new
plan: a repeat search is often a founder asking for more, and the same
customer queries would bring back the companies already found. Reuse happens
only when all of these hold:

- the earlier search belongs to the same caller (`caller_service`);
- its brief has exactly the same `product`, `customer_types` and `where`.
  `already_found` and `exclude` may differ: step 3 never reads them;
- it completed less than `reuse_competitors_days` ago (1, `core/policy.py`),
  so a bad competitor list is searched again the next day;
- its plan was made by the model, not the fallback, and it found at least one
  competitor;
- it did not reuse an earlier search itself, so the day counts from when the
  competitors were really searched.

The result's `usage` says `reused_from` (the earlier search's id) and
`reused_competitors`. Anything in doubt, a database error included, means
step 3 runs as usual.

## What is in each folder

| Folder | Holds |
|---|---|
| `api/` | The HTTP routes and the service behind them |
| `jobs/` | The background job. It builds every client and runs the steps |
| `core/` | The limits (`policy.py`), the step order (`steps.py`), what steps pass on (`state.py`), the runner, the reasons a customer is removed |
| `steps/` | One folder per step |
| `shared/` | Helpers two or more steps use: web search, page reads, model calls, text, ranking |
| `schemas/` | The brief, the result, and what each model call answers |
| `models/`, `db/` | Our tables and the queries on them |

A step folder looks the same each time: `stage.py` runs it, `prompt.py` is what
the model is told, `rules.py` is what code checks afterwards. `stage.py` is the
place to start reading.

## Step 6 in short

1. `site_reader.py` reads each customer's home page and one more page, with no
   model. Our fetcher goes first, robots.txt before anything else. Olostep
   reads only a page that needs a browser.
2. `facts.py` picks the lines that matter for this product.
3. `people.py` reads the company's own people (the people collector, same
   rules and opt-outs) at the same time. Only job titles, and whether an email
   exists, are kept in memory. `prompt.py` puts all customers in one numbered
   list with a PEOPLE line each. One call answers for each: size, keep or
   remove, why, a quote, and the number of the person to write to. Over 60
   customers: two calls at the same time, split evenly.
4. `rules.py` decides. A quote counts only if those exact words were read. A
   kind the founder did not exclude is never removed for its kind. A customer
   the model forgot stays, at the end of the list.
5. The model also says which customer type each one IS, or "none". A "none"
   is removed as `not_a_fit`, even when the model would keep it (an event
   caterer is not a software house). A different type of the same kind moves
   the customer to that type. A size the type states in plain words ("50+
   staff", "fewer than 50 people", `sizes.py`) removes a company only when the
   model gives a staff count outside it; an unknown count never removes it.
   A reason that only repeats one of the type's signs, with nothing read
   that says it, is not shown.
6. A company known only for a technology in its public code on GitHub, with no
   page that says it does or needs what the product is for, is removed as
   `not_a_fit`: using a tool is not a reason to buy.
7. Somebody whose job title names another employer ("CTO, Globex" on Acme's
   page) is left out of the people (`employers.py`). Acme quotes them, it does
   not employ them. `inroad-api` has the same rules in `services/employers.py`:
   change both together.

If the model is unavailable, the list is kept and the result says it was not
checked.

Every site and company is read in one go, best ranked first. The best 8
(`first_wave`) are decided first, as soon as they are read. After 8 seconds
(`first_wave_read_seconds`) the wave stops waiting: the best ranked customers
already read (site and people) take the places of the slow ones, at least
`first_wave_min` (3) of them. A slow one is not dropped and not judged half
read: its reads carry on and it is decided with the rest. The rest are asked
as soon as they are read, without waiting for the first answer. Because both
waves are read at once, the shared window is twice `research_seconds` and
`people_seconds`. The final list is in ranked order whichever wave a
customer was in.

The ones the first wave keeps are shown at once, with their ways to reach
them (`core/live.py`, in Redis per search and attempt). While the search is
`running`, the status read returns them as `customers`; when it completes,
the final list over every customer replaces them. A list that fits one call
with room for the first wave makes two calls instead of one; a list that
already needs two calls has no first wave. Saving the early list never fails
a search. `result.timings` has `first_wave_read` (research start until the
first wave was read) and `first_wave` (until it was decided and shown).

## The early list

While step 4 is still searching, a running search already shows customers
(`core/early.py`). They carry `checking: true`: found by a search, not yet
researched or decided. A row is built only from what the source gave (name,
website if known, kind, which search found it, the source's own words), with no
model call and no extra request. The founder's own product, competitors known
by then, `already_found`, excluded names and customers named on the founder's
own site are left out, and a competitor learned later leaves the list.

- Each company source, then places and groups, adds its finds as it answers.
  Up to `early_list_size` (10, `core/policy.py`; 0 turns it off) rows, one
  source taking at most half.
- Nothing waits for the competitors that does not need their names: the map's
  places and companies of a trade are shown as each city is read, and saved
  data first runs its need phrases and job titles (run again with the
  competitor names for the result). A row that turns out to be a competitor
  leaves the list. Web results, competitors' customer pages and job boards
  cannot show early: they need a model call or the competitors.
- A row stays once shown. Rows are ordered by the listed order of their source,
  not by which answered first.
- After step 5 only shortlisted rows stay, filled up from the shortlist.
- When step 6 decides, decided customers come first (`checking: false`), the
  rejected ones disappear and the rest stay as checking.

The stored result never holds a checking row. `timings` gains
`{"stage": "first_live", "ms": ..., "first_live_seconds": ...}`: how long
after the search started the first customer was shown.

## Rules that decide what a customer is shown

- **Job boards** (`steps/companies/sources/discovery.py`): a post that fits a
  planned role matches that role (2 points). One that only shares a word about
  the work with a role ("Data Engineer", "Data Extraction Engineer") matches
  under its own real title for 1 point. One that shares nothing, or is a
  general job ("Software Engineer"), is dropped. Helpers: `shared/job_titles.py`.
- **GitHub**: general technologies (Python, JavaScript, Node.js, Java, Go, Rust,
  SQL, React, Docker, Git, AWS, API, AI and similar) are dropped from the plan.
  No technology left means GitHub is off.
- **People shown to the AI** (`steps/research/titles.py`): the wanted title
  itself first (CTO equals Chief Technology Officer), then a senior person of
  the same team, then the leader of the company, then the rest by seniority.
  Rank words (chief, officer, head, director) alone never make a match. Text
  that is not a job title (ends with ":" or over 8 words) is skipped. The same
  idea as `introlee-api` `services/buyer_match.py`.
- **Management Board** and **Executive Board** headings are staff. Board of
  Directors, Supervisory Board, Our board and advisory boards stay as they
  are. A heading like "Global Leadership" starts a new section
  (`app/people/extract.py`, extractor version v3).
- **Over the limit**: good customers cut only by the limit of 20 per kind are
  counted as `over_the_limit` in the result's removed counts.
- **Website searches** for companies without a site run at the same time.
- **Places and communities** obey the plan like the other five searches. A
  type with map categories always keeps places on.
- **Companies of a trade** (accounting firms, law firms, private schools,
  software houses) are found on the map too. The plan gives such a type map
  categories, and code then drops its job titles and need phrases: job boards
  find anyone hiring an accountant, not accounting firms. They become leads, so
  a firm the web search also found is one company, and only those with a
  website are taken, because their size and people are read there.
- **Reading the map**: Overture's catalogue says which area each file covers, so
  only the one or two files with the city are opened, not all 16
  (`steps/places/overture.py`). The map is on by default. Every search in the
  worker takes turns reading it, within 256 MB, because the server is small. A
  city is saved for 60 days, so only its first search reads the map.
- **No place on the map** (`steps/places/web.py`): when a wanted kind of local
  place has none because the map is off (`CUSTOMER_SEARCH_PLACES_ENABLED`), has
  no such category or has nothing in that city, the web is searched for it, for
  example "dental clinics in Leeds". One model call picks the places. Names and
  links come from the results, never from the model, and a note says the web was
  used.
- **No city named**: with only countries in the brief, the plan picks up to 2
  cities to look in, and a note tells the founder which.
- **Not read**: a company whose site could not be read ranks after every
  company whose site was.

## Step 7 in short

`steps/contacts/rules.py` gives each customer one route. It makes no request.

| Kind | Route |
|---|---|
| Company or place | Its contact page, else its listed phone |
| Community | An invite or "join" link on its page, else the page |
| Person | Their public page |

No person is named in a search result. The result holds only `buyer_id` (the
person step 6 chose, checked against that customer's own PEOPLE line) and
`people_found`. Names and emails stay in the people tables, which honour
opt-outs and deletion; `introlee-api` reads them with that id.

## Rules for this folder

- Code only this pipeline uses lives here. No other pipeline imports from it.
- Code other pipelines use too (the fetcher, the Olostep client, the LLM
  providers, company discovery) stays where it is and is imported.
- Keep `__init__.py` and `steps/__init__.py` free of imports: `app/models`
  imports our tables, so an import there becomes a circle.

Outside this folder there is only wiring: the router in `app/main.py`, the job
in `app/jobs/worker.py`, the tables in `app/models/__init__.py`, the settings
(`CUSTOMER_SEARCH_*`) and the migrations, which Alembic needs in one place.

## Adding a step

Make `steps/<name>/stage.py` with a class that has a `name` and
`run(state)` (see `core/stage.py`), and add it to `core/steps.py`.

## Tests

`tests/founder_customers/`, one file per step. No test uses the network.

## Read my site

`POST /v1/product-reads` reads a founder's own website and suggests the Your
product rows. It is a short run of its own (`jobs/read_product.py`, table
`product_reads`) and reuses the job seeker's company research instead of new
reading code:

1. `steps/product/setting.py` gives the shared discovery, crawl and
   extraction services a product setting: about 10 pages (home, about,
   product, pricing, customers), and the hiring, leadership and engineering
   extractors switched off. The job seeker's own defaults do not change.
2. Our fetcher reads first, robots.txt before anything. Olostep fills only
   the gaps it leaves (`app/crawl/source_gaps.py`), at most 3 calls.
3. The company profile and products extractors keep their checked quotes.
4. `steps/product/prompt.py` makes one summary call, shaped after findaly's
   product reading: one-liner, category, price, who pays, features, customers
   named on the site, and up to 4 kinds of customer.
5. `steps/product/rules.py` keeps a value only when its words are on a page
   we read; customer names must appear on the site. Kinds of customer and
   buyer titles without such words are Introlee's judgement and say so.
