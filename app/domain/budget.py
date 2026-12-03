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
from collections.abc import Callable
from enum import StrEnum
from typing import Protocol

from app.domain.job_board import JobBoardPolicy, ScanReason
from app.domain.signal_policy import ProviderLimits, SignalCollectionPolicy
from app.domain.signals import SignalFailureCode, SignalProvider, site_key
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
        self.detail_reads_made = 0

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

    def try_reserve_detail_read(self) -> bool:
        """One per-job detail read, from its own allowance (never
        max_total_requests, which stays the listings'). False - stop reading
        details, not an error - once the allowance is spent or too little
        of the deadline is left to spend it safely."""
        if self.remaining_time() < self._policy.detail_min_remaining_seconds:
            return False
        if self.detail_reads_made >= self._policy.max_total_detail_requests:
            return False
        self.detail_reads_made += 1
        return True

    def check_deadline(self) -> None:
        if self.remaining_time() <= 0:
            raise JobBoardBudgetExceededError(
                ScanReason.BUDGET_EXHAUSTED, "overall_timeout_seconds exceeded"
            )


class BudgetScope(StrEnum):
    """Which limit a signal request ran into."""

    RUN = "run"
    PROVIDER = "provider"
    HOST = "host"


class SignalBudgetExceededError(Exception):
    """Not a BudgetExceededError, so SafeFetcher lets it propagate unchanged
    (as it does JobBoardBudgetExceededError) and the provider maps it."""

    def __init__(self, code: SignalFailureCode, scope: BudgetScope, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.scope = scope
        self.message = message


class SignalBudget:
    """Fourth sibling of the budgets above, for one signal run (one company).
    It is not handed to SafeFetcher itself: each provider asks scope() for a
    ScopedSignalBudget per host, and every request attempt made through that
    scope - retries included, since SafeFetcher charges each attempt -
    counts against the run, the provider and the host together. A
    provider's deadline starts the first time it asks for a scope.

    `clock` is injectable (monotonic seconds) so limits and deadlines are
    tested deterministically."""

    def __init__(
        self,
        policy: SignalCollectionPolicy,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._policy = policy
        self._clock = clock
        self._started_at = clock()
        self.requests_made = 0
        self._provider_requests: dict[SignalProvider, int] = {}
        self._provider_started_at: dict[SignalProvider, float] = {}
        self._host_requests: dict[str, int] = {}

    def scope(self, provider: SignalProvider, host: str) -> ScopedSignalBudget:
        limits = self._policy.limits_for(provider)
        self._provider_started_at.setdefault(provider, self._clock())
        return ScopedSignalBudget(self, provider, site_key(host), limits)

    def requests_for_provider(self, provider: SignalProvider) -> int:
        return self._provider_requests.get(provider, 0)

    def requests_for_host(self, host: str) -> int:
        return self._host_requests.get(site_key(host), 0)

    def remaining_time(self) -> float:
        elapsed = self._clock() - self._started_at
        return max(0.0, self._policy.overall_timeout_seconds - elapsed)

    def check_deadline(self) -> None:
        if self.remaining_time() <= 0:
            raise SignalBudgetExceededError(
                SignalFailureCode.DEADLINE_EXCEEDED,
                BudgetScope.RUN,
                "overall_timeout_seconds exceeded",
            )

    def _provider_remaining(self, provider: SignalProvider, limits: ProviderLimits) -> float:
        elapsed = self._clock() - self._provider_started_at[provider]
        return max(0.0, limits.deadline_seconds - elapsed)

    def _check_provider_deadline(self, provider: SignalProvider, limits: ProviderLimits) -> None:
        if self._provider_remaining(provider, limits) <= 0:
            raise SignalBudgetExceededError(
                SignalFailureCode.DEADLINE_EXCEEDED,
                BudgetScope.PROVIDER,
                f"{provider.value} deadline exceeded",
            )

    def _charge(
        self, provider: SignalProvider, host: str, limits: ProviderLimits, amount: int = 1
    ) -> None:
        # Check everything before counting anything, so a refused request (or
        # reservation) leaves every counter exactly as it was.
        self.check_deadline()
        self._check_provider_deadline(provider, limits)
        if self.requests_made + amount > self._policy.max_total_requests:
            raise SignalBudgetExceededError(
                SignalFailureCode.BUDGET_EXHAUSTED, BudgetScope.RUN, "max_total_requests exceeded"
            )
        if self._provider_requests.get(provider, 0) + amount > limits.max_requests:
            raise SignalBudgetExceededError(
                SignalFailureCode.BUDGET_EXHAUSTED,
                BudgetScope.PROVIDER,
                f"{provider.value} max_requests exceeded",
            )
        if self._host_requests.get(host, 0) + amount > limits.max_requests_per_host:
            raise SignalBudgetExceededError(
                SignalFailureCode.BUDGET_EXHAUSTED,
                BudgetScope.HOST,
                f"{provider.value} max_requests_per_host exceeded",
            )
        self._add(provider, host, amount)

    def _add(self, provider: SignalProvider, host: str, amount: int) -> None:
        self.requests_made += amount
        self._provider_requests[provider] = self._provider_requests.get(provider, 0) + amount
        self._host_requests[host] = self._host_requests.get(host, 0) + amount


class ScopedSignalBudget:
    """One provider's view of the run budget for one host. Satisfies the
    Budget protocol, so it is what a provider passes to SafeFetcher.fetch."""

    def __init__(
        self,
        run: SignalBudget,
        provider: SignalProvider,
        host: str,
        limits: ProviderLimits,
    ) -> None:
        self._run = run
        self.provider = provider
        self.host = host
        self._limits = limits

    def consume_request(self) -> None:
        self._run._charge(self.provider, self.host, self._limits)

    def reserve(self, amount: int) -> SignalBudgetReservation:
        """Charge `amount` requests up front, all or nothing, for work this
        budget cannot meter itself - the discovery fallback, which runs on
        its own DiscoveryBudget inside WebsiteDiscoveryService. settle() then
        refunds what was not used. Unsettled means fully charged, so a
        discovery that fails without reporting its count still counts at its
        maximum: every request is accounted for in the run budget."""
        if amount <= 0:
            raise ValueError("a reservation must be positive")
        self._run._charge(self.provider, self.host, self._limits, amount)
        return SignalBudgetReservation(self._run, self.provider, self.host, amount)

    def check_deadline(self) -> None:
        self._run.check_deadline()
        self._run._check_provider_deadline(self.provider, self._limits)

    def remaining_time(self) -> float:
        return min(
            self._run.remaining_time(), self._run._provider_remaining(self.provider, self._limits)
        )


class SignalBudgetReservation:
    def __init__(self, run: SignalBudget, provider: SignalProvider, host: str, amount: int) -> None:
        self._run = run
        self._provider = provider
        self._host = host
        self.amount = amount
        self.settled = False

    def settle(self, used: int) -> None:
        """Refund the unused part. `used` above the reservation is clamped:
        the reservation was the cap the reserved work was run under, so it
        cannot have used more."""
        if self.settled:
            raise RuntimeError("a reservation is settled once")
        self.settled = True
        refund = self.amount - min(max(used, 0), self.amount)
        if refund:
            self._run._add(self._provider, self._host, -refund)


class FeedBudget:
    """A request ceiling and a deadline for one intake run of a feed source
    (a run that reads a source, not a company). Satisfies the Budget
    protocol. Raises SignalBudgetExceededError, which SafeFetcher lets
    propagate unchanged, like the signal budget above.

    `clock` is injectable (monotonic seconds) so limits and deadlines are
    tested deterministically."""

    def __init__(
        self,
        *,
        max_requests: int,
        deadline_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_requests <= 0 or deadline_seconds <= 0:
            raise ValueError("max_requests and deadline_seconds must be positive")
        self._max_requests = max_requests
        self._deadline_seconds = deadline_seconds
        self._clock = clock
        self._started_at = clock()
        self.requests_made = 0

    def consume_request(self) -> None:
        self.check_deadline()
        if self.requests_made >= self._max_requests:
            raise SignalBudgetExceededError(
                SignalFailureCode.BUDGET_EXHAUSTED, BudgetScope.RUN, "max_requests exceeded"
            )
        self.requests_made += 1

    def remaining_time(self) -> float:
        return max(0.0, self._deadline_seconds - (self._clock() - self._started_at))

    def check_deadline(self) -> None:
        if self.remaining_time() <= 0:
            raise SignalBudgetExceededError(
                SignalFailureCode.DEADLINE_EXCEEDED, BudgetScope.RUN, "deadline exceeded"
            )
