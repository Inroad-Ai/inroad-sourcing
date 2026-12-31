# Job seeker: opportunity index

One table, `sourcing.opportunity_evidence`, holds every piece of public
evidence that a company may be hiring. Each row belongs to a domain that is
already proven (a board link, a site match or a recorded proof) and has a tier:

| Tier | Evidence | Fresh for |
| --- | --- | --- |
| open_role | an opening read from the company's own board | 7 days from last seen |
| likely_hiring | an active `hiring_announcement` signal (HN, Bluesky, first party) | 45 days |
| early_signal | an active `funding` signal | 120 days |

Identity is `(source, external_ref)`, so a posting or post seen twice is one row.

## Flow

- `jobs/project.py` (cron, every 10 minutes, fixed job id) runs
  `services/projection.py`: open postings -> `open_role`, closed postings expire
  theirs, active hiring and funding signals -> evidence, invalidated ones expire.
  Keyset reads from `opportunity_index_progress`, one transaction per batch, so
  it resumes and repeats safely. Then stale rows expire and old expired rows are
  purged.
- `POST /v1/opportunities/search` (research:read) answers from the table only:
  a role matches when every word of it is in the evidence's words. Company-level
  evidence (hiring post, funding) rides along with an opening. Funding with
  nothing else needs `include_early`. Unknown country never drops a row; strict
  fit stays in introlee-api Stage B.
- `GET /v1/opportunities/coverage`: active evidence by country and tier, and how
  far each projection has read.

Off unless `OPPORTUNITY_INDEX_ENABLED=true` (re-checked every run; routes answer
503 `opportunity_index_disabled`). The request carries roles, keywords, places and
flags only: never a user id, name, email or resume text.

New free sources (Form D, GDELT, new careers pages) add rows through
`db/evidence.upsert_many` with a new `source`; nothing else changes.
