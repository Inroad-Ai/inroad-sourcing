"""The seven searches a customer search can run, by name, and which of them
finds a customer for each `found_by` source. One place, so the plan, the
searches and the list agree."""

from __future__ import annotations

COMPETITOR_CUSTOMERS = "competitor_customers"
WEB_SEARCH = "web_search"
JOB_BOARDS = "job_boards"
SAVED_DATA = "saved_data"
GITHUB = "github"
PLACES = "places"
COMMUNITIES = "communities"

SEARCH_NAMES: tuple[str, ...] = (
    COMPETITOR_CUSTOMERS,
    WEB_SEARCH,
    JOB_BOARDS,
    SAVED_DATA,
    GITHUB,
    PLACES,
    COMMUNITIES,
)

# Each customer's `found_by` entry says which source found it; this says which
# of the seven searches that source belongs to.
SEARCH_OF_SOURCE: dict[str, str] = {
    "competitor_customers": COMPETITOR_CUSTOMERS,
    "web_search": WEB_SEARCH,
    "company_discovery": JOB_BOARDS,
    "job_posts": SAVED_DATA,
    "hn_posts": SAVED_DATA,
    "yc": SAVED_DATA,
    "betalist": SAVED_DATA,
    "github": GITHUB,
    "overture": PLACES,
}


def search_of(source: str) -> str | None:
    return SEARCH_OF_SOURCE.get(source)
