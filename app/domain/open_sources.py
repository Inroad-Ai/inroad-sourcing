"""Types for the free, keyless open-data sources (app/discovery/open_sources/).
Pure: no network, no database.

Each source is described by an OpenSource spec: the one host it may call,
the pages to request for a given day, and a pure parser that turns one
response body into register leads. One generic service
(app/services/open_source_intake.py) runs every spec the same way, and one
job module (app/jobs/open_source_intakes.py) gives each its own cron."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from app.domain.api_quota import QuotaRule
from app.domain.register_discovery import RegisterEntry


class OpenSourceParseError(Exception):
    """The body is not what the source normally returns."""


@dataclass(frozen=True)
class Page:
    """One request. `query` groups the pages of one paged search: after a
    page with fewer than `page_size` raw rows (or a failed page) the rest of
    that query is skipped. `page_size=None` means a single, unpaged request."""

    url: str
    query: str = ""
    page_size: int | None = None
    json_body: bytes | None = None


@dataclass(frozen=True)
class ParsedPage:
    entries: list[RegisterEntry]
    # Rows the source returned before any filtering; drives paging.
    raw_rows: int


@dataclass(frozen=True)
class OpenSource:
    source: str
    host: str
    licence: str
    pages: Callable[[date], list[Page]]
    parse: Callable[[bytes, date], ParsedPage]
    # The platform's published allowances; every request is counted against
    # them before it is sent (app/db/api_quota.py).
    quotas: tuple[QuotaRule, ...] = ()
    # Gap between requests, for per-minute/second rate limits.
    min_interval_seconds: float = 1.0
