# Founder finding customers (sourcing side)

A founder describes a product. This pipeline finds its competitors, then the
companies, local places, communities and people who could buy it, reads them,
and keeps the ones that fit. `inroad-api` starts a search and collects the
result; its half is `inroad-api/app/pipelines/founder_customers/`.

## The steps

They run in the order listed in `core/steps.py`.

| Step | What it does | Folder | Model calls |
|---|---|---|---|
| 1. Save and start | Takes the brief, saves the search, queues the job | `api/`, `jobs/find_customers.py` | 0 |
| 2. Plan | Writes the words to search for | `steps/plan/` | 1 |
| 3. Competitors | Searches the web, keeps up to 10 | `steps/competitors/` | 1 |
| 4. Gather | Runs 4a, 4b and 4c at the same time | `steps/gather/` | |
| 4a. Companies | Own data, discovery, names on the web, GitHub | `steps/companies/` | 1 or 2 |
| 4b. Places | Overture Maps, one saved copy per city | `steps/places/` | 0 |
| 4c. Groups and people | Web search | `steps/groups/` | 1 |
| 5. Clean and shortlist | Merges repeats, drops chains, closed and excluded ones, ranks. Companies known only from a competitor's customer page get at most 10 of the 40 places | `rules.py` in each 4x folder, `shared/ranking.py` | 0 |
| Websites (between 5 and 6) | A website for companies found by name only: the page that named them is on their own site, or links to it. Never guessed | `steps/websites/` | 0 |
| 6. Research and decide | Reads every site once, then one call decides about all of them | `steps/research/` | 1 |
| 7. Ways to reach them | Contact page, join link, profile or phone, from pages step 6 read | `steps/contacts/` | 0 |

Naming a person is the second half of step 7 and lives in `inroad-api`
(`services/buyers.py` there). Step 8, their email address, is there too (`services/emails.py`).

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
3. `prompt.py` puts all customers in one numbered list. One call answers for
   each: size, keep or remove, why, and a quote.
4. `rules.py` decides. A quote counts only if those exact words were read. A
   kind the founder did not exclude is never removed for its kind. A customer
   the model forgot stays, at the end of the list.

If the model is unavailable, the list is kept and the result says it was not
checked.

## Step 7 in short

`steps/contacts/rules.py` gives each customer one route. It makes no request.

| Kind | Route |
|---|---|
| Company or place | Its contact page, else its listed phone |
| Community | An invite or "join" link on its page, else the page |
| Person | Their public page |

No person is named in a search result. Names stay in the people collector,
which honours opt-outs and deletion; `inroad-api` asks it directly.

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
   buyer titles without such words are Inroad's judgement and say so.
