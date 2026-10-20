"""One mutable object threaded through every stage of a discovery or crawl
run. Every network request and every candidate URL examined goes through
this - not a scattered counter per module - so a future code path can't
accidentally make an unbounded request without also being handed (and thus
bound by) the budget.

The Budget protocol lets app/net/fetcher.py's SafeFetcher.fetch() accept
either a DiscoveryBudget or a CrawlBudget structurally, without either
depending on the other or on a shared base class."""

from __future__ import annotations

import time
from typing import Protocol

from app.domain.job_board import JobBoardPolicy, ScanReason
from app.domain.website_crawl import CrawlFailureReason, CrawlPolicy
from app.domain.website_discovery import DiscoveryFailureReason, DiscoveryPolicy


class Budget(Protocol):
    def consume_request(self) -> None: ...
    def check_deadline(self) -> None: ...


class BudgetExceededError(Exception):
    def __init__(self, reason: DiscoveryFailureReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


class DiscoveryBudget:
    def __init__(self, policy: DiscoveryPolicy) -> None:
        self._policy = policy
        self._started_at = time.monotonic()
        self.requests_made = 0
        self.sitemaps_seen = 0
        self.urls_examined = 0

    def consume_request(self) -> None:
        self.check_deadline()
        if self.requests_made >= self._policy.max_total_requests:
            raise BudgetExceededError(
                DiscoveryFailureReason.DISCOVERY_BUDGET_EXHAUSTED,
                "max_total_requests exceeded",
            )
        self.requests_made += 1

    def consume_sitemap(self, *, depth: int) -> None:
        if depth > self._policy.max_sitemap_depth:
            raise BudgetExceededError(
                DiscoveryFailureReason.SITEMAP_LIMIT_REACHED,
                "max_sitemap_depth exceeded",
            )
        if self.sitemaps_seen >= self._policy.max_sitemaps:
            raise BudgetExceededError(
                DiscoveryFailureReason.SITEMAP_LIMIT_REACHED,
                "max_sitemaps exceeded",
            )
        self.sitemaps_seen += 1

    def consume_url_examination(self) -> None:
        if self.urls_examined >= self._policy.max_urls_examined:
            raise BudgetExceededError(
                DiscoveryFailureReason.SITEMAP_LIMIT_REACHED,
                "max_urls_examined exceeded",
            )
        self.urls_examined += 1

    def remaining_time(self) -> float:
        elapsed = time.monotonic() - self._started_at
        return max(0.0, self._policy.overall_timeout_seconds - elapsed)

    def check_deadline(self) -> None:
        if self.remaining_time() <= 0:
            raise BudgetExceededError(
                DiscoveryFailureReason.DISCOVERY_BUDGET_EXHAUSTED,
                "overall_timeout_seconds exceeded",
            )


class CrawlBudgetExceededError(Exception):
    def __init__(self, reason: CrawlFailureReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


class CrawlBudget:
    """Sibling to DiscoveryBudget, not a subclass - different policy type,
    different failure-reason enum, but the same method shapes, so it
    satisfies the Budget protocol structurally and is a drop-in for
    SafeFetcher.fetch()."""

    def __init__(self, policy: CrawlPolicy) -> None:
        self._policy = policy
        self._started_at = time.monotonic()
        self.requests_made = 0
        self.pages_fetched = 0

    def consume_request(self) -> None:
        self.check_deadline()
        if self.requests_made >= self._policy.max_total_requests:
            raise CrawlBudgetExceededError(
                CrawlFailureReason.CRAWL_BUDGET_EXHAUSTED,
                "max_total_requests exceeded",
            )
        self.requests_made += 1

    def consume_page(self) -> None:
        if self.pages_fetched >= self._policy.max_pages:
            raise CrawlBudgetExceededError(
                CrawlFailureReason.CRAWL_BUDGET_EXHAUSTED,
                "max_pages exceeded",
            )
        self.pages_fetched += 1

    def remaining_time(self) -> float:
        elapsed = time.monotonic() - self._started_at
        return max(0.0, self._policy.overall_timeout_seconds - elapsed)

    def check_deadline(self) -> None:
        if self.remaining_time() <= 0:
            raise CrawlBudgetExceededError(
                CrawlFailureReason.CRAWL_DEADLINE_EXCEEDED,
                "overall_timeout_seconds exceeded",
            )


class JobBoardBudgetExceededError(Exception):
    def __init__(self, reason: ScanReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


class JobBoardBudget:
    """Third sibling of DiscoveryBudget/CrawlBudget: same method shapes, so
    it satisfies the Budget protocol structurally and is a drop-in for
    SafeFetcher.fetch(). One instance is shared by every board scanned in a
    run, so the request and time limits bound the whole ingestion stage."""

    def __init__(self, policy: JobBoardPolicy) -> None:
        self._policy = policy
        self._started_at = time.monotonic()
        self.requests_made = 0

    def consume_request(self) -> None:
        self.check_deadline()
        if self.requests_made >= self._policy.max_total_requests:
            raise JobBoardBudgetExceededError(
                ScanReason.BUDGET_EXHAUSTED, "max_total_requests exceeded"
            )
        self.requests_made += 1

    def remaining_time(self) -> float:
        elapsed = time.monotonic() - self._started_at
        return max(0.0, self._policy.overall_timeout_seconds - elapsed)

    def check_deadline(self) -> None:
        if self.remaining_time() <= 0:
            raise JobBoardBudgetExceededError(
                ScanReason.BUDGET_EXHAUSTED, "overall_timeout_seconds exceeded"
            )
