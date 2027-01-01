# Meet people: finding people (sourcing side)

A user says who they want to meet, why, and where. This pipeline finds real,
public people that public pages name, with the page and its words as proof.
`introlee-api` starts a search, reads the team pages of the companies found,
scores the people and looks up emails; its half is
`introlee-api/app/pipelines/meet_people/`.

## The steps

| Step | What it does | Folder | Model calls |
|---|---|---|---|
| 1. Save and start | Takes the brief, saves the search, queues the job | `api/`, `jobs/find_people.py` | 0 |
| 2. Plan (AI 1) | Kinds, roles, topics, places and search phrases. Skipped when the request brings the plan (a wider round). Up to 2 tries on its own budget, never taken from the page calls. Without the model, a plan from the user's words | `steps/plan/` | up to 2 |
| 3. Search | The round's searches through Olostep. Code sorts each result: team page, event, article, "Top 10" list, or dropped. A team page needs a team, people, about or similar path and a title that names the site itself. Job boards, careers pages and recruiters are dropped (`not_a_company`); mentor and speaker directories are not read for names (`directory_page`, `DIRECTORY_HOSTS`) | `steps/search/` | 0 |
| 4. Pages (AI 2) | Reads team pages first (3 in round 0, 1 in a wider round), then events, then articles, with Olostep so pages drawn by JavaScript are read. One call per 3 pages lists the people named, with title, company and place as the page states them. The model is also told the plan's topics and the user's reason, on one line each, as data, only to put the best fit first. On a team page the company is the site's own name and domain, set by code. Page text is cleaned (images, links and broken characters) before quotes are cut. "Top 10" pages give companies by their links | `steps/pages/` | up to 4 |
| 5. GitHub | Only when the plan wants developers: GitHub's users search by language and place (2 at most), then up to 10 public profiles and each one's 5 most recently pushed repositories. Drops no name, fewer than 20 followers, no push in 365 days. The quote and `context` show the bio and up to 3 repositories. Free, no Olostep credits. On 403 or 429 GitHub stops for this search with a note | `steps/github/` | 0 |
| 6. Gates | Code only: first nobody who asked to be removed (below), then a real name, the name in the quote, a title or org, a current role (`former`, `ex-`, `previously`, `retired` are `not_current`), the role fits, not skipped, not an advisor or investor unless asked, repeats merged, at most 3 per org. GitHub people skip the title checks: the search found them by language and place | `steps/gates/` | 0 |
| 7. Still there | Only when the request names an `employer`: up to 5 people are looked up by name, one search each (at most 75 credits, own budget), and one model call each says left, current or unclear. Code keeps a verdict only when its quote is in the result it names. Whoever left is dropped (`left_employer`); the others carry `at_employer`. Someone on the employer's own team page is not looked up | `steps/employer/` | up to 8 |

A "too vague" plan stops after step 2: nothing more is searched, the result
says `needs_detail`.

## Showing people early

Up to 2 of round 0's 6 searches go out in the user's own words while the plan
is being made, unless the request has fewer than 2 meaningful words. Pages are
read as soon as one search finds them, at most 9 before every search is back.
The first page is named alone, the later ones up to three at a time. Each
progress event carries `counts` (`searches`, `pages_read`). People shown early
pass the same checks as the final list, removal requests included.

A request the plan then calls too vague may have spent those 2 searches.

## Stopping

`POST /v1/people-searches/{id}/cancel` asks a queued or running search to
stop. The job checks before each search, page read, model call and GitHub
call, then runs the gates on what it has and ends `completed` with a note.
Pages are named a few at a time, so people found before the stop are kept. It does not count against the create quota.

## Rounds

`introlee-api` widens when too few people pass. It sends the same brief with
`round` 1 or 2 and the plan of round 0, under a new `request_id`
(`run_id:round`). Round 0 searches the narrowest place; rounds 1 and 2 the
next place; round 2 also searches by the role synonyms, each with the plan's
first topic, and always keeps one of the plan's own searches about it.

## Contact page and "open to talk"

`links.contact` is a link already on a page we read, whose words or path say
contact: on an organization's own team page, a page of that site; or a page of
the person's own site. No extra page is read. Never a mail or phone link, a
link with a query, or an address. The contact page of an event or news site is
not the person's.

`open_to_talk` is `{quote, url}`: the page's own whole sentence saying the
person is happy to be contacted, to mentor or to have a coffee chat. The model
points at a sentence; code (`shared/openness.py`) keeps it only when it is on
the page, is this person's (names them, or sits under their name's heading, or
on their own page), holds a phrase from a small list, and has no negation, past
tense, question, address or number. A GitHub bio is checked the same way. Null
means not known, never "no".

## Removal requests

Before anyone is shown, early or final, GitHub people included,
`steps/gates/removed.py` asks the suppression ledger
(`people_api.unsuppressed_names`) about each name under their organization's
domain, their own site and the pages that named them. When one record is
refused, the other records of that name with the company missing or written
shorter go too, in every later check of the search; a namesake at a different
company stays. Those removed are counted as `removed`. It fails closed: without a usable `PEOPLE_SUPPRESSION_KEYS`
nobody is shown. Email and profile-link suppressions are not checked here.

## Cut-off searches

At the 180 second limit the running step is cut off, and what was found goes
through the gates: the search ends `completed` with a note, or `failed` when
there is no person and no company. A failed step, or a run still going 20
seconds past the limit, keeps the people already found the same way, and ends
`failed` when there are none.

## Limits

`core/policy.py`. Round 0: 6 searches (15 credits each) and 18 page reads
(1 each), so at most 108 credits. Rounds 1 and 2: 3 and 3, at most 48. The
budgets count every request, retries included, and a refused call is never
sent. At most 4 model calls to read pages, plus 2 for the plan; no page is
read when no call is left to look at it. Team page reads come out of the
same read budget: at most 3 in round 0 and 1 in a wider round. GitHub: at
most 24 requests a round (2 searches, 10 profiles, 10 repository reads).
180 seconds for the whole search, then up to 20 to check what was found. At the
limit, the people found so far are checked and kept. The searches run together,
pages are read a few at a time, and a page that takes over 25 seconds is skipped.

## What a result never holds

A person the page does not name, a quote the page does not have, a link or a
date from the model. `seen_at` is when we read the page; search results carry
no date. No user id, no user name, no email address (the request refuses one).
The only email in a result is one a developer made public on GitHub
(`email`), never a GitHub noreply address. A GitHub quote is the profile's
name and bio as GitHub shows them, then up to 3 repositories.

A company carries `team_page_read`: true when its team page was read here,
so `introlee-api` does not read it again.

## Reused from the founder pipeline

Web search, page reads and the model call helper come from
`founder_customers/shared/`, only through `shared/founder_helpers.py`. If
those change, that is the one file to fix, and
`tests/people_search/test_founder_helpers.py` fails first.

## Tests

`tests/people_search/`. No test uses the network: Olostep is the real client
over `httpx.MockTransport`, the model is a fake.
