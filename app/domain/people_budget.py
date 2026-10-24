"""Request budget for one people collection run (PR #8). Pure. See
docs/people/DESIGN.md section 13.

A parallel of SignalBudget (D7 - app/domain/budget.py is not touched):
every request attempt, retries and redirect hops included, is charged to
the run, the provider and the host together, and a refused charge leaves
every counter exactly as it was. The error deliberately does not
subclass BudgetExceededError, so SafeFetcher lets it propagate unchanged
and the provider maps it to a failure code. There is no reserve(): people
collection has no self-metering sub-step to reserve for."""

from __future__ import annotations

import time
from collections.abc import Callable
from enum import StrEnum

from app.domain.people import PeopleProvider
from app.domain.people_outcomes import PeopleFailureCode
from app.domain.people_policy import PeopleCollectionPolicy, PeopleProviderLimits


class PeopleBudgetScope(StrEnum):
    RUN = "run"
    PROVIDER = "provider"
    HOST = "host"


class PeopleBudgetExceededError(Exception):
    def __init__(self, code: PeopleFailureCode, scope: PeopleBudgetScope, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.scope = scope
        self.message = message


def host_key(host: str) -> str:
    """Lowercased, trailing dot and a leading `www.` removed: the root site
    and its www variant share one host budget."""
    normalized = host.strip().lower().rstrip(".")
    return normalized[4:] if normalized.startswith("www.") else normalized


class PeopleBudget:
    """`clock` is injectable (monotonic seconds) so limits and deadlines are
    tested deterministically."""

    def __init__(
        self,
        policy: PeopleCollectionPolicy,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._policy = policy
        self._clock = clock
        self._started_at = clock()
        self.requests_made = 0
        self._provider_requests: dict[PeopleProvider, int] = {}
        self._provider_started_at: dict[PeopleProvider, float] = {}
        self._host_requests: dict[str, int] = {}

    def scope(self, provider: PeopleProvider, host: str) -> ScopedPeopleBudget:
        limits = self._policy.limits_for(provider)
        self._provider_started_at.setdefault(provider, self._clock())
        return ScopedPeopleBudget(self, provider, host_key(host), limits)

    def requests_for_provider(self, provider: PeopleProvider) -> int:
        return self._provider_requests.get(provider, 0)

    def requests_for_host(self, host: str) -> int:
        return self._host_requests.get(host_key(host), 0)

    def remaining_time(self) -> float:
        return max(0.0, self._policy.overall_timeout_seconds - (self._clock() - self._started_at))

    def check_deadline(self) -> None:
        if self.remaining_time() <= 0:
            raise PeopleBudgetExceededError(
                PeopleFailureCode.DEADLINE_EXCEEDED,
                PeopleBudgetScope.RUN,
                "overall_timeout_seconds exceeded",
            )

    def _provider_remaining(self, provider: PeopleProvider, limits: PeopleProviderLimits) -> float:
        elapsed = self._clock() - self._provider_started_at[provider]
        return max(0.0, limits.deadline_seconds - elapsed)

    def _check_provider_deadline(
        self, provider: PeopleProvider, limits: PeopleProviderLimits
    ) -> None:
        if self._provider_remaining(provider, limits) <= 0:
            raise PeopleBudgetExceededError(
                PeopleFailureCode.DEADLINE_EXCEEDED,
                PeopleBudgetScope.PROVIDER,
                f"{provider.value} deadline exceeded",
            )

    def _charge(self, provider: PeopleProvider, host: str, limits: PeopleProviderLimits) -> None:
        # Check everything before counting anything.
        self.check_deadline()
        self._check_provider_deadline(provider, limits)
        if self.requests_made + 1 > self._policy.max_total_requests:
            raise PeopleBudgetExceededError(
                PeopleFailureCode.BUDGET_EXHAUSTED,
                PeopleBudgetScope.RUN,
                "max_total_requests exceeded",
            )
        if self._provider_requests.get(provider, 0) + 1 > limits.max_requests:
            raise PeopleBudgetExceededError(
                PeopleFailureCode.BUDGET_EXHAUSTED,
                PeopleBudgetScope.PROVIDER,
                f"{provider.value} max_requests exceeded",
            )
        if self._host_requests.get(host, 0) + 1 > limits.max_requests_per_host:
            raise PeopleBudgetExceededError(
                PeopleFailureCode.BUDGET_EXHAUSTED,
                PeopleBudgetScope.HOST,
                f"{provider.value} max_requests_per_host exceeded",
            )
        self.requests_made += 1
        self._provider_requests[provider] = self._provider_requests.get(provider, 0) + 1
        self._host_requests[host] = self._host_requests.get(host, 0) + 1


class ScopedPeopleBudget:
    """One provider's view of the run budget for one host. Satisfies the
    Budget protocol (consume_request, check_deadline) structurally."""

    def __init__(
        self,
        run: PeopleBudget,
        provider: PeopleProvider,
        host: str,
        limits: PeopleProviderLimits,
    ) -> None:
        self._run = run
        self.provider = provider
        self.host = host
        self._limits = limits

    def consume_request(self) -> None:
        self._run._charge(self.provider, self.host, self._limits)

    def check_deadline(self) -> None:
        self._run.check_deadline()
        self._run._check_provider_deadline(self.provider, self._limits)

    def remaining_time(self) -> float:
        return min(
            self._run.remaining_time(), self._run._provider_remaining(self.provider, self._limits)
        )
