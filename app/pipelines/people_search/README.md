# Meet people: finding people (sourcing side)

A user says who they want to meet, why, and where. This pipeline finds real,
public people that public pages name, with the page and its words as proof.
`inroad-api` starts a search, reads the team pages of the companies found,
scores the people and looks up emails; its half is
`inroad-api/app/pipelines/meet_people/`.

## The steps

| Step | What it does | Folder | Model calls |
|---|---|---|---|
| 1. Save and start | Takes the brief, saves the search, queues the job | `api/`, `jobs/find_people.py` | 0 |
| 2. Plan (AI 1) | Kinds, roles, topics, places and search phrases. Skipped when the request brings the plan (a wider round). Up to 2 tries on its own budget, never taken from the page calls. Without the model, a plan from the user's words | `steps/plan/` | up to 2 |
| 3. Search | The round's searches through Olostep. Code sorts each result: team page, event, article, "Top 10" list, or dropped. A team page needs a team, people, about or similar path and a title that names the site itself. Job boards, careers pages and recruiters are dropped (`not_a_company`); mentor and speaker directories are not read for names (`directory_page`, `DIRECTORY_HOSTS`) | `steps/search/` | 0 |
| 4. Pages (AI 2) | Reads team pages first (3 in round 0, 1 in a wider round), then events, then articles, with Olostep so pages drawn by JavaScript are read. One call per 3 pages lists the people named, with title, company and place as the page states them. On a team page the company is the site's own name and domain, set by code. Page text is cleaned (images, links and broken characters) before quotes are cut. "Top 10" pages give companies by their links | `steps/pages/` | up to 4 |
| 5. GitHub | Only when the plan wants developers: GitHub's users search by language and place (2 at most), then up to 10 public profiles and each one's 5 most recently pushed repositories. Drops no name, fewer than 20 followers, no push in 365 days. The quote and `context` show the bio and up to 3 repositories. Free, no Olostep credits. On 403 or 429 GitHub stops for this search with a note | `steps/github/` | 0 |
| 6. Gates | Code only: a real name, the name in the quote, a title or org, a current role (`former`, `ex-`, `previously`, `retired` are `not_current`), the role fits, not skipped, not an advisor or investor unless asked, repeats merged, at most 3 per org. GitHub people skip the title checks: the search found them by language and place | `steps/gates/` | 0 |

A "too vague" plan stops after step 2: nothing is searched, the result says
`needs_detail`.

## Stopping

`POST /v1/people-searches/{id}/cancel` asks a queued or running search to
stop. The job checks before each search, page read, model call and GitHub
call, then runs the gates on what it has and ends `completed` with a note.
Pages are read and named three at a time, so people found before the stop are
kept. It does not count against the create quota.

## Rounds

`inroad-api` widens when too few people pass. It sends the same brief with
`round` 1 or 2 and the plan of round 0, under a new `request_id`
(`run_id:round`). Round 0 searches the narrowest place; rounds 1 and 2 the
next place; round 2 also takes the role synonyms.

## Limits

`core/policy.py`. Round 0: 6 searches (15 credits each) and 18 page reads
(1 each), so at most 108 credits. Rounds 1 and 2: 3 and 3, at most 48. The
budgets count every request, retries included, and a refused call is never
sent. At most 4 model calls to read pages, plus 2 for the plan; no page is
read when no call is left to look at it. Team page reads come out of the
same read budget: at most 3 in round 0 and 1 in a wider round. GitHub: at
most 24 requests a round (2 searches, 10 profiles, 10 repository reads).
180 seconds for the whole search. At the limit, the people found so far are
checked and kept. The searches run together, pages are read a few at a time, and
a page that takes over 25 seconds is skipped.

## What a result never holds

A person the page does not name, a quote the page does not have, a link or a
date from the model. `seen_at` is when we read the page; search results carry
no date. No user id, no user name, no email address (the request refuses one).
The only email in a result is one a developer made public on GitHub
(`email`), never a GitHub noreply address. A GitHub quote is the profile's
name and bio as GitHub shows them, then up to 3 repositories.

A company carries `team_page_read`: true when its team page was read here,
so `inroad-api` does not read it again.

## Reused from the founder pipeline

Web search, page reads and the model call helper come from
`founder_customers/shared/`, only through `shared/founder_helpers.py`. If
those change, that is the one file to fix, and
`tests/people_search/test_founder_helpers.py` fails first.

## Tests

`tests/people_search/`. No test uses the network: Olostep is the real client
over `httpx.MockTransport`, the model is a fake.
