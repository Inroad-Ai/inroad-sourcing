"""Pure types for Olostep, the optional second acquisition provider. The
first-party crawler stays the default for every official page; Olostep is
only asked to fill specific gaps the crawl left (see
app/crawl/source_gaps.py), under a hard per-run call budget.

No httpx here - the client is app/net/olostep.py."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

ACQUIRED_VIA_CRAWLER = "crawler"
ACQUIRED_VIA_OLOSTEP = "olostep"


class OlostepOperation(StrEnum):
    # A site-restricted web search, for an official page the crawl never found.
    SEARCH = "search"
    # A rendered fetch, for an official page the crawler got too little text from.
    SCRAPE = "scrape"


@dataclass(frozen=True)
class OlostepPolicy:
    # Billable requests per research run, retries included. 0 disables Olostep.
    max_calls: int = 4
    max_searches: int = 2
    max_scrapes: int = 3
    # Below this many clean characters an official page counts as unread: the
    # same floor extraction uses (ExtractionPolicy.min_document_chars).
    thin_page_chars: int = 200
    # A search returns links; at most this many are fetched per gap.
    max_hits_per_search: int = 1
    max_markdown_chars: int = 50_000
    # Shared, public-data cache: a domain's results are reused for this long.
    cache_ttl_seconds: int = 24 * 3600

    def __post_init__(self) -> None:
        if self.max_calls < 0:
            raise ValueError("max_calls must not be negative")


DEFAULT_OLOSTEP_POLICY = OlostepPolicy()


class OlostepError(Exception):
    """Messages carry a status or reason at most, never response bodies."""


class OlostepUnavailable(OlostepError):
    pass


class OlostepRejected(OlostepError):
    pass


class OlostepAuthError(OlostepError):
    pass


class OlostepBudgetExceeded(OlostepError):
    pass


# Credits Olostep bills per request (docs.olostep.com, features/search and
# features/scrapes, read 2026-12-12): a search is 15, a markdown scrape 1.
SEARCH_CREDITS = 15
SCRAPE_CREDITS = 1


class OlostepCallBudget:
    """Per-run ceiling on billable Olostep requests. Reserved before each
    request, retries included, so a refused call is never sent."""

    def __init__(self, max_calls: int) -> None:
        if max_calls < 0:
            raise ValueError("max_calls must not be negative")
        self.max_calls = max_calls
        self.calls = 0

    def reserve(self) -> None:
        if self.calls >= self.max_calls:
            raise OlostepBudgetExceeded(f"run Olostep budget of {self.max_calls} spent")
        self.calls += 1

    @property
    def remaining(self) -> int:
        return self.max_calls - self.calls


@dataclass(frozen=True)
class SearchHit:
    url: str
    title: str | None = None
    # The result's snippet. Data only: never fetched, never trusted.
    description: str | None = None


@dataclass
class OlostepUsage:
    """What one run asked of Olostep, for the crawl summary and logs."""

    max_calls: int = 0
    calls: int = 0
    searches: int = 0
    scrapes: int = 0
    cache_hits: int = 0
    failures: int = 0
    documents_added: int = 0
    documents_replaced: int = 0
    duplicates_skipped: int = 0
    refused: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "provider": "olostep",
            "max_calls": self.max_calls,
            "calls": self.calls,
            "searches": self.searches,
            "scrapes": self.scrapes,
            "cache_hits": self.cache_hits,
            "failures": self.failures,
            "documents_added": self.documents_added,
            "documents_replaced": self.documents_replaced,
            "duplicates_skipped": self.duplicates_skipped,
            "refused": self.refused[:20],
            "gaps": self.gaps,
        }
