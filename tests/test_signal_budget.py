"""SignalBudget / ScopedSignalBudget (app/domain/budget.py): every request
attempt is charged to the run, the provider and the host, deadlines are
enforced at both levels, and the budget composes with SafeFetcher's retries.
The clock is injected, so nothing here depends on wall time."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from types import MappingProxyType

import httpx
import pytest

from app.domain.budget import BudgetScope, SignalBudget, SignalBudgetExceededError
from app.domain.signal_policy import (
    DEFAULT_SIGNAL_POLICY,
    FIRST_PARTY_LIMITS,
    GDELT_LIMITS,
    SIGNAL_DISCOVERY_POLICY,
    SignalCollectionPolicy,
)
from app.domain.signals import SignalFailureCode, SignalProvider
from app.net.fetcher import SafeFetcher
from tests.mock_transport import StreamingMockTransport, streaming_response

FP = SignalProvider.FIRST_PARTY
GD = SignalProvider.GDELT


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _policy(*, run_requests: int = 40, fp_requests: int = 37, fp_per_host: int = 37):
    return SignalCollectionPolicy(
        max_total_requests=run_requests,
        # Tiny host limits need a tinier discovery fallback to stay valid.
        discovery_fallback=replace(SIGNAL_DISCOVERY_POLICY, max_total_requests=1),
        providers=MappingProxyType(
            {
                FP: replace(
                    FIRST_PARTY_LIMITS, max_requests=fp_requests, max_requests_per_host=fp_per_host
                ),
                GD: GDELT_LIMITS,
            }
        ),
    )


def _exhaust(scope, times: int) -> None:
    for _ in range(times):
        scope.consume_request()


@contextmanager
def _expect(code: SignalFailureCode, scope: BudgetScope):
    with pytest.raises(SignalBudgetExceededError) as info:
        yield
    assert info.value.code is code
    assert info.value.scope is scope


def test_requests_are_charged_to_run_provider_and_host():
    budget = SignalBudget(DEFAULT_SIGNAL_POLICY, clock=FakeClock())
    budget.scope(FP, "acme.com").consume_request()
    assert budget.requests_made == 1
    assert budget.requests_for_provider(FP) == 1
    assert budget.requests_for_host("acme.com") == 1


def test_www_and_bare_host_share_one_host_budget():
    budget = SignalBudget(_policy(fp_per_host=2, fp_requests=5), clock=FakeClock())
    budget.scope(FP, "www.acme.com").consume_request()
    budget.scope(FP, "ACME.com").consume_request()
    with _expect(SignalFailureCode.BUDGET_EXHAUSTED, BudgetScope.HOST):
        budget.scope(FP, "acme.com").consume_request()


def test_host_limit_does_not_block_other_hosts():
    budget = SignalBudget(_policy(fp_per_host=2, fp_requests=5), clock=FakeClock())
    _exhaust(budget.scope(FP, "acme.com"), 2)
    budget.scope(FP, "blog.acme.com").consume_request()
    assert budget.requests_for_provider(FP) == 3


def test_provider_limit_spans_hosts():
    budget = SignalBudget(_policy(fp_per_host=2, fp_requests=3), clock=FakeClock())
    _exhaust(budget.scope(FP, "a.acme.com"), 2)
    budget.scope(FP, "b.acme.com").consume_request()
    with _expect(SignalFailureCode.BUDGET_EXHAUSTED, BudgetScope.PROVIDER):
        budget.scope(FP, "c.acme.com").consume_request()


def test_run_limit_spans_providers():
    budget = SignalBudget(
        _policy(run_requests=25, fp_requests=24, fp_per_host=24), clock=FakeClock()
    )
    _exhaust(budget.scope(FP, "acme.com"), 24)
    budget.scope(GD, "api.gdeltproject.org").consume_request()
    with _expect(SignalFailureCode.BUDGET_EXHAUSTED, BudgetScope.RUN):
        budget.scope(GD, "api.gdeltproject.org").consume_request()


def test_a_refused_request_changes_no_counter():
    budget = SignalBudget(_policy(fp_per_host=2, fp_requests=5), clock=FakeClock())
    scope = budget.scope(FP, "acme.com")
    _exhaust(scope, 2)
    with pytest.raises(SignalBudgetExceededError):
        scope.consume_request()
    assert (budget.requests_made, budget.requests_for_provider(FP)) == (2, 2)
    assert budget.requests_for_host("acme.com") == 2


def test_run_deadline_stops_every_provider():
    clock = FakeClock()
    budget = SignalBudget(DEFAULT_SIGNAL_POLICY, clock=clock)
    scope = budget.scope(GD, "api.gdeltproject.org")
    clock.advance(DEFAULT_SIGNAL_POLICY.overall_timeout_seconds)
    with _expect(SignalFailureCode.DEADLINE_EXCEEDED, BudgetScope.RUN):
        scope.consume_request()
    assert budget.requests_made == 0


def test_provider_deadline_starts_when_the_provider_starts():
    clock = FakeClock()
    budget = SignalBudget(DEFAULT_SIGNAL_POLICY, clock=clock)
    clock.advance(30)  # e.g. the first-party provider ran first
    gdelt = budget.scope(GD, "api.gdeltproject.org")
    clock.advance(GDELT_LIMITS.deadline_seconds - 1)
    gdelt.consume_request()
    clock.advance(1)
    with _expect(SignalFailureCode.DEADLINE_EXCEEDED, BudgetScope.PROVIDER):
        gdelt.consume_request()
    with _expect(SignalFailureCode.DEADLINE_EXCEEDED, BudgetScope.PROVIDER):
        gdelt.check_deadline()


def test_a_second_scope_for_the_same_provider_keeps_its_deadline():
    clock = FakeClock()
    budget = SignalBudget(DEFAULT_SIGNAL_POLICY, clock=clock)
    budget.scope(GD, "api.gdeltproject.org")
    clock.advance(GDELT_LIMITS.deadline_seconds)
    with _expect(SignalFailureCode.DEADLINE_EXCEEDED, BudgetScope.PROVIDER):
        budget.scope(GD, "api.gdeltproject.org").consume_request()


def test_remaining_time_is_the_tighter_of_run_and_provider():
    clock = FakeClock()
    budget = SignalBudget(DEFAULT_SIGNAL_POLICY, clock=clock)
    scope = budget.scope(FP, "acme.com")
    assert scope.remaining_time() == FIRST_PARTY_LIMITS.deadline_seconds
    clock.advance(40)
    late = budget.scope(GD, "api.gdeltproject.org")
    assert late.remaining_time() == GDELT_LIMITS.deadline_seconds
    clock.advance(20)
    assert late.remaining_time() == 0.0
    assert budget.remaining_time() == DEFAULT_SIGNAL_POLICY.overall_timeout_seconds - 60


async def test_retries_count_against_the_budget_and_the_error_propagates():
    """SafeFetcher charges every attempt, and converts only the discovery
    budget's error - so a signal budget error reaches the provider as-is."""
    attempts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        return streaming_response(503)

    budget = SignalBudget(_policy(fp_per_host=2, fp_requests=5), clock=FakeClock())
    fetcher = SafeFetcher(DEFAULT_SIGNAL_POLICY.fetch, transport=StreamingMockTransport(handler))
    try:
        with _expect(SignalFailureCode.BUDGET_EXHAUSTED, BudgetScope.HOST):
            await fetcher.fetch("https://acme.com/feed.xml", budget=budget.scope(FP, "acme.com"))
    finally:
        await fetcher.aclose()
    assert len(attempts) == 2
    assert budget.requests_for_host("acme.com") == 2


# --- reservations (discovery fallback accounting) ----------------------------------


def test_a_reservation_is_charged_up_front_and_settled_to_actual_use():
    budget = SignalBudget(DEFAULT_SIGNAL_POLICY, clock=FakeClock())
    scope = budget.scope(FP, "acme.com")
    reservation = scope.reserve(SIGNAL_DISCOVERY_POLICY.max_total_requests)
    assert budget.requests_made == 12
    reservation.settle(5)
    assert (budget.requests_made, budget.requests_for_provider(FP)) == (5, 5)
    assert budget.requests_for_host("acme.com") == 5


def test_an_unsettled_reservation_stays_fully_charged():
    """A discovery that dies without reporting its count is counted at its cap."""
    budget = SignalBudget(DEFAULT_SIGNAL_POLICY, clock=FakeClock())
    budget.scope(FP, "acme.com").reserve(12)
    assert budget.requests_made == 12


@pytest.mark.parametrize(("used", "charged"), [(-3, 0), (12, 12), (99, 12)])
def test_settled_use_is_clamped_to_the_reservation(used, charged):
    budget = SignalBudget(DEFAULT_SIGNAL_POLICY, clock=FakeClock())
    budget.scope(FP, "acme.com").reserve(12).settle(used)
    assert budget.requests_made == charged


def test_a_reservation_settles_once():
    reservation = (
        SignalBudget(DEFAULT_SIGNAL_POLICY, clock=FakeClock()).scope(FP, "a.com").reserve(1)
    )
    reservation.settle(1)
    with pytest.raises(RuntimeError):
        reservation.settle(1)


def test_a_reservation_that_does_not_fit_is_refused_whole():
    budget = SignalBudget(_policy(fp_per_host=10, fp_requests=20), clock=FakeClock())
    scope = budget.scope(FP, "acme.com")
    _exhaust(scope, 5)
    with _expect(SignalFailureCode.BUDGET_EXHAUSTED, BudgetScope.HOST):
        scope.reserve(6)
    assert budget.requests_made == 5
    scope.reserve(5)
    assert budget.requests_made == 10


def test_reserved_requests_count_against_the_run_ceiling():
    """The ceiling covers everything: fallback discovery + collection + GDELT."""
    budget = SignalBudget(DEFAULT_SIGNAL_POLICY, clock=FakeClock())
    first_party = budget.scope(FP, "acme.com")
    first_party.reserve(12)
    _exhaust(first_party, FIRST_PARTY_LIMITS.max_requests - 12)
    _exhaust(budget.scope(GD, "api.gdeltproject.org"), GDELT_LIMITS.max_requests)
    assert budget.requests_made == 39 <= DEFAULT_SIGNAL_POLICY.max_total_requests


@pytest.mark.parametrize("amount", [0, -1])
def test_a_reservation_must_be_positive(amount):
    with pytest.raises(ValueError):
        SignalBudget(DEFAULT_SIGNAL_POLICY, clock=FakeClock()).scope(FP, "a.com").reserve(amount)
