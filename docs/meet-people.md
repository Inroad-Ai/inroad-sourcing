# Meet people in introlee-sourcing

This document explains what this repository does for Meet people, from start to finish. It was checked against the code on branch `feat/meet-people-v2`. For the detail of each step and its limits, read the [pipeline README](../app/pipelines/people_search/README.md). "Our work" below means the Meet people changes made after commit `2d016e0`. Changes that teammates made in the same period are marked as theirs.

## 1. What this repo does for Meet people

A user says who they want to meet, where and why. This repo searches public web pages and GitHub and returns real people that those pages name, with the page and its words as proof. It does not rank or match people, look up email addresses, or write or send messages: `introlee-api` does those. It knows nothing about the user, and only `introlee-api` calls it, never the browser.

The **pipeline** is the fixed list of steps that runs one search. It lives in `app/pipelines/people_search/`. A **worker** is the separate process that runs it in the background (the job library is arq).

## 2. The flow from start to finish

Example: Liam wants to meet climate founders in Berlin.

```mermaid
flowchart TD
    A["inroad-web<br/>Liam fills the form"] -->|who, why, where| B["inroad-api<br/>owns the run"]
    B -->|"POST /v1/people-searches"| C["inroad-sourcing API<br/>saves the search"]
    C -->|search id, on Redis queue| D["inroad-sourcing worker<br/>1 plan"]
    D -->|search phrases| E["2 search<br/>web search provider"]
    E -->|sorted page links| F["3 pages<br/>page reader + AI"]
    F -->|named people| G["4 GitHub<br/>developers only"]
    G -->|all people| H["5 gates<br/>removal and checks"]
    H -->|result| I[("Postgres<br/>people_searches")]
    B -->|"GET /v1/people-searches/id"| C
    C -->|reads| I
    C -->|status, people, companies| B
```

The "Saved in" line below matters when something breaks: Postgres keeps the search, and Redis only keeps short-lived views of it (2 hours).

1. **Liam clicks search.** `introlee-web` sends the form to `introlee-api`. That side is explained in the documents of those repos.
2. **`introlee-api` starts a search.** In: `who` ("climate founders"), `why`, `where` (["Berlin"]), who to leave out or skip, the round number, and a `request_id` (`run_id:round`). No user id, and a request holding an email address is refused. Out: status 202 (accepted) and a search id, at once. Saved in: table `people_searches`. The same `request_id` sent twice gives the same search. Fails when: the service token is wrong, people search is off (503), the hourly quota is used up (429), or the job cannot be queued (the search is marked `failed`).
3. **The worker claims the search.** It takes a lease (a time-limited lock), so two workers cannot run the same search. A 5-minute sweep queues a search again if its worker died, at most 2 attempts.
4. **Plan.** In: the words of the request. An AI call returns job titles, other titles, topics, places (narrow to wide, for example Berlin then Germany) and search phrases. Saved in: the `plan` column when the search ends. If the model fails, code builds a simple plan from the user's own words and adds a note. If `who` is too vague, nothing is searched and the result says `needs_detail`.
5. **Search.** Code adds "Berlin" to each phrase and runs 6 searches together. Code sorts every result into team page, event, article or "Top 10" list, and drops job boards, careers pages and directories. Team pages also become a list of companies. If no search provider has a key, the result says the web was not searched.
6. **Pages.** The pages are read (a page slower than 25 seconds is skipped). Each batch of up to 3 pages goes to one AI call, which lists the people named. Code then keeps a person only when the exact name is on the page and a quote can be cut from it. If an AI call fails, page reading stops there, the people already named are kept, and a note says so.
7. **GitHub.** Only when the plan asks for developers, so not for Liam's founders. It uses GitHub's own API, no AI. A refusal from GitHub ends this step only.
8. **Gates.** Code only. First it removes anyone who asked to be removed. Then it checks each person (section 7), merges repeats, keeps at most 3 per organization and 40 per round. Each dropped person is counted by reason, never by name.
9. **Save and read back.** The people, companies, counts, notes and costs are saved in the `result` column. `introlee-api` polls the GET route. While the search runs it also gets the progress steps and an early list of people (`partial_people`), which has been through the same gates.
10. **Widen.** If too few people pass `introlee-api`'s own checks, it sends the same request with `round` 1 or 2 and the plan of round 0. There is no planning call then. Rounds 1 and 2 search the next place (Germany); round 2 also searches by the other job titles, each with the first topic.

**Stop, time limit, failure.** `introlee-api` can ask a search to stop (`POST .../cancel`). The worker checks before each new paid call, then finishes with what it has. A search has 180 seconds. When time runs out or a step crashes, the people already found still go through the gates and are returned with a note. If a crash or the time limit leaves nothing to show, the search ends `failed` with an error code.

One example person in a result (invented data):

```json
{"name": "Person A", "title": "Founder", "org": "Example Co", "org_domain": "example.com",
 "email": null, "open_to_talk": null,
 "sources": [{"url": "https://example.com/team", "kind": "company_site", "quote": "Person A, Founder"}]}
```

## 3. The AI parts

There are two, and **neither is an agent**: neither decides what happens next. Each is a single call that returns JSON (structured text), and code decides the order of steps. This repo does not use LangGraph. Both calls existed before our work.

| | Plan call | Page-reading call |
|---|---|---|
| Job | Turn "who I want to meet" into search words | List the people a few web pages name |
| Is given | `who`, `why`, `where`, `leave_out` | What is wanted, the topics, the reason, and the cleaned text of up to 3 pages |
| Returns | Kinds of person, titles, topics, places, queries, a "too vague" flag, follow-up questions | For each person: name, title, company, place, quote, page number, and the "open to talk" sentence |
| Calls per search | Round 0 only, up to 2 tries | Usually up to 6 in round 0 and 1 in a wider round |
| Code checks after | Trims lengths and counts, removes links and addresses, keeps only known kinds | Exact name on the page, quote cut by code, company and place checked against the page, open-to-talk rules |
| When refused or failed | A plan made from the user's words | Page reading stops, people already found are kept |
| Our change | Wider rounds (code, not the call) keep the subject in every search | Is told the topics and reason as data; can point at an "open to talk" sentence |

**Which model.** `LLM_PROVIDER` picks the provider, and each provider has its own key and model setting. If it has no key or model, neither call runs. If it is rate-limited or down, any other provider that has both a key and a model is tried. The plan has its own budget of 2 calls, so it never takes calls away from page reading.

**Why untrusted text is safe here.** Web pages and the user's words are sent only as data, separate from the instructions. The model never chooses a web address, and code checks what it says against the page.

## 4. What we added

No new route and no new table. The routes and the `people_searches` table existed before. Two new fields are stored inside the existing `result` JSON: `links.contact` and `open_to_talk`.

| Part | What it is for | New or changed | Main file |
|---|---|---|---|
| Removal requests | A person who asked to be removed is never shown | New | `steps/gates/removed.py` |
| Open to talk | Keep a page's own sentence saying a person welcomes contact | New | `shared/openness.py`, `steps/pages/rules.py` |
| Contact page link | A contact link that is already on a page we read | New field | `steps/pages/rules.py` |
| Keep people after a cut-off or crash | A paid search does not come back empty | Changed | `jobs/find_people.py`, `core/runner.py` |
| Better fit and wider rounds | Page reader knows the subject and reason; round 2 keeps the subject | Changed | `steps/pages/prompt.py`, `steps/plan/rules.py` |

File paths are under `app/pipelines/people_search/`. The new tests are in `tests/people_search/`.

**Changed by teammates, not by us, in the same period:** keeping people at the time limit with parallel searches and a page time limit; more page reads and people per search, with a changed planning prompt and role checks; merging the same person found twice; and shared pacing of web search calls. These came in when `staging` was merged into our branch.

## 5. Settings in env

**Our work added no new setting.** Compared with the base commit, our only change to `.env.example` is a comment saying that people search needs `PEOPLE_SUPPRESSION_KEYS`. What changed is that a setting which already existed is now required for people search.

The two that matter most:

| Name | What it does and why | Needed | Default | When missing |
|---|---|---|---|---|
| `PEOPLE_SEARCH_ENABLED` | Master switch. Off by default, because a search costs money and handles data about people | Yes | `false` | Create returns 503; the worker also refuses queued searches |
| `PEOPLE_SUPPRESSION_KEYS` | Secret keys used to look up removal requests. The list of removed people stores only scrambled codes (HMAC), not names, so without the key nobody can be checked | Yes | none | **Searches run and cost money, but show nobody.** The service still starts and only logs an error. A badly written value stops startup |

The keys must include every key version already used in the removal list. The expected format is written in `.env.example`. Never commit a real value.

Settings that existed before and that people search also needs:

| Name | For | Needed | When missing |
|---|---|---|---|
| `PEOPLE_SEARCH_QUOTA_RUNS_PER_HOUR` | Searches per hour for each calling service (all users of `introlee-api` together; each wider round counts) | Optional, default 30 | Default applies |
| `OLOSTEP_API_KEY`, `OLOSTEP_API_KEYS`, `FIRECRAWL_API_KEYS`, `TAVILY_API_KEYS`, `TINYFISH_API_KEYS`, `KEENABLE_API_KEYS` | Web search and page reading | At least one that can search and one that can read | Web is not searched; only GitHub can find people |
| `WEB_SEARCH_PROVIDERS`, `WEB_READ_PROVIDERS` | Order in which providers are tried | Optional | Defaults apply |
| `OLOSTEP_MAX_CALLS_PER_MINUTE`, `OLOSTEP_MIN_INTERVAL_MS`, `OLOSTEP_MAX_IN_FLIGHT` (from a teammate) | Stay under the provider's rate limit | Optional | Defaults apply |
| `LLM_PROVIDER` and that provider's key and model | The two AI calls | Needed for good results | Weak plan and no page is read for names |
| `GITHUB_TOKEN` | Higher GitHub limits | Optional | Works, with lower limits |
| `DATABASE_URL`, `REDIS_URL`, `ARQ_QUEUE_NAME` | Saving, queue, progress, quota. The queue name must differ from `introlee-api`'s | Yes | No search can run |
| `SERVICE_AUTH_TRUSTED_ISSUERS`, `RESEARCH_COLLECT_CALLERS`, `RESEARCH_READ_CALLERS` | Public keys and names of the services allowed to call | Yes | Calls are refused |

## 6. How it fits our architecture

| Layer (folder inside the pipeline) | What it does |
|---|---|
| `api/` | Checks the caller and quota, saves and queues. No business logic |
| `jobs/` | Builds the clients and budgets, runs the pipeline, records the outcome |
| `core/` | Step order, limits, progress, early list, cancel |
| `steps/` | One folder per step: plan, search, pages, github, gates |
| `db/`, `models/`, `schemas/` | Queries, the table, and the request and answer shapes |
| `shared/` | The one place that borrows helpers from the founder pipeline |

Reused, not built again: web search, page reading and the model call helper from the founder pipeline; the service sign-in and quota of the research routes; the shared web provider pool; the safe fetcher for GitHub; and the removal list that company reads already use. Companies whose team pages were not read here are read later by `introlee-api` through `/v1/company-people`; its document explains that.

## 7. Rules it must never break

| Rule | Where it is enforced |
|---|---|
| A removed person is not shown, early or final. If the check cannot be done, nobody is shown | `steps/gates/removed.py`, used by the gates, the early list and the cut-off path |
| No invented person: the exact name must be on the page, with words of that page | `steps/pages/rules.py`, then `steps/gates/rules.py` |
| No guessed email. The only email returned is one a developer made public on GitHub | `steps/github/rules.py`; the page path never sets an email |
| "Open to talk" is only the page's own sentence about that person. Empty means unknown, never "no" | `shared/openness.py`, `steps/pages/rules.py` |
| A contact link is one already on a page we read, never an address or tracked link | `steps/pages/rules.py` |
| The request holds no email address and no user identity | `schemas/search.py` |
| Spending is capped: at most 108 web search credits in round 0 and 48 in a wider round; at most 8 page-reading requests and 2 plan requests, retries included | `core/policy.py` |

"No email means no message" is a rule of Meet people, but it is enforced in `introlee-api`, because this repo sends no messages.

## 8. Known limits and open points

- **Removal can miss a person.** If the only record found has no company, the check cannot tie it to the removal request, so the person can be shown. A name or company written differently can also slip through. Email and profile-link removals are not checked in people search.
- **The early list can be ahead.** A record can appear before the record that would have removed it arrives, and `introlee-api` may keep the early list.
- **Removal can drop too much.** A refused record with no company, or a site that opted out, can drop others with the same name.
- **Erasure across all sites** is only written when the caller asks for it, and no script or code in this repo asks for it.
- **Open-to-talk detection is a small phrase list**, so it misses many ways of saying it.
- **Not yet proven live.** No real search was run after `staging` was merged. After the merge only the people search tests were run here, not the whole test suite. A server started before the merge runs the old code until restarted.
- **To check:** the model reads cleaned page text while quote checks use the page text itself. Tests pass, but how often this drops a real person has not been measured.
