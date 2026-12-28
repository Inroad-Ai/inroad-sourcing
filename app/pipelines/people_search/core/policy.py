"""Limits and error codes for a people search (app/pipelines/people_search/)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.domain.olostep import SCRAPE_CREDITS, SEARCH_CREDITS

PEOPLE_SEARCH_JOB_NAME = "find_people"
PEOPLE_SEARCH_MAX_ATTEMPTS = 2
MAX_ROUND = 2


@dataclass(frozen=True)
class PeopleSearchPolicy:
    # Searching ends here; the people found by then are checked and kept.
    deadline_seconds: float = 180.0
    # One page that is slow to load never holds up the others for longer.
    page_read_seconds: float = 25.0
    # Model requests for the whole search, provider retries included.
    max_llm_calls: int = 8
    # Olostep per round. Round 0 searches widest; rounds 1 and 2 widen.
    max_searches_round0: int = 6
    # Of those, how many go out in the user's own words while the plan is made.
    max_early_searches: int = 2
    max_reads_round0: int = 18
    # Pages taken before every search is back, so a better page found late
    # still has a read left.
    max_reads_while_searching: int = 9
    # Pages of the round being read at one moment.
    max_reads_at_once: int = 9
    max_searches_round_n: int = 3
    max_reads_round_n: int = 3
    # Credit caps. Searches are 15, reads 1, retries included.
    max_credits_round0: int = 108
    max_credits_round_n: int = 48
    max_people_per_round: int = 40
    max_pages_per_llm_call: int = 3
    max_companies_per_round: int = 5
    max_per_org: int = 3
    max_quote_chars: int = 300
    # Page text sent to the model, per page.
    max_page_chars: int = 12_000
    # Plan limits. Code trims, the model is only asked.
    max_roles: int = 6
    max_role_synonyms: int = 8
    max_topics: int = 6
    max_places: int = 4
    max_queries: int = 6
    max_widen_prompts: int = 3
    max_term_chars: int = 80
    rate_limit_wait_seconds: float = 20.0
    # Team pages read with Olostep and the page model, out of the round's reads.
    max_team_page_reads_round0: int = 3
    max_team_page_reads_round_n: int = 1
    # The plan call's own budget, apart from the page-reading calls.
    plan_llm_attempts: int = 2
    # GitHub developers (free): user searches per round, then profiles read,
    # then one repository list per profile for the newest push.
    max_github_searches: int = 2
    max_github_profiles: int = 10
    max_context_chars: int = 1000
    # A search about one employer: people looked up by name, one search each,
    # and one model call each, on budgets of their own.
    max_employer_checks: int = 5
    max_results_per_check: int = 10
    max_employer_llm_calls: int = 8

    def __post_init__(self) -> None:
        for searches, reads, cap in (
            (self.max_searches_round0, self.max_reads_round0, self.max_credits_round0),
            (self.max_searches_round_n, self.max_reads_round_n, self.max_credits_round_n),
        ):
            if searches * SEARCH_CREDITS + reads * SCRAPE_CREDITS > cap:
                raise ValueError("a round's searches and reads must fit its credit cap")

    def searches_for(self, round_: int) -> int:
        return self.max_searches_round0 if round_ == 0 else self.max_searches_round_n

    def reads_for(self, round_: int) -> int:
        return self.max_reads_round0 if round_ == 0 else self.max_reads_round_n

    def team_page_reads_for(self, round_: int) -> int:
        return self.max_team_page_reads_round0 if round_ == 0 else self.max_team_page_reads_round_n


DEFAULT_PEOPLE_SEARCH_POLICY = PeopleSearchPolicy()


class PeopleSearchErrorCode(StrEnum):
    SEARCH_DISABLED = "search_disabled"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    ABANDONED = "abandoned"
    DISPATCH_FAILED = "dispatch_failed"
    DISPATCH_LOST = "dispatch_lost"
    UNEXPECTED_ERROR = "unexpected_error"


PEOPLE_SEARCH_ERROR_MESSAGES = {
    PeopleSearchErrorCode.SEARCH_DISABLED: "People search is turned off.",
    PeopleSearchErrorCode.DEADLINE_EXCEEDED: "The search did not finish in time.",
    PeopleSearchErrorCode.ABANDONED: "The search was interrupted too many times.",
    PeopleSearchErrorCode.DISPATCH_FAILED: "The search could not be queued.",
    PeopleSearchErrorCode.DISPATCH_LOST: "The search was queued but never started.",
    PeopleSearchErrorCode.UNEXPECTED_ERROR: "The search failed unexpectedly.",
}


def people_search_job_id(search_id: object, attempt: int) -> str:
    return f"people-search:{search_id}:{attempt}"
