"""People collection policy and request budget (DESIGN.md section 13):
one 20-request ceiling, every attempt charged to run, provider and host,
and a refused charge changes no counter."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from app.domain.budget import BudgetExceededError
from app.domain.people import PeopleProvider
from app.domain.people_budget import (
    PeopleBudget,
    PeopleBudgetExceededError,
    PeopleBudgetScope,
    host_key,
)
from app.domain.people_outcomes import PeopleFailureCode
from app.domain.people_policy import (
    DEFAULT_PEOPLE_POLICY,
    FIRST_PARTY_LIMITS,
    PROBE_PATHS,
    PeopleCollectionPolicy,
    PeopleFetchPolicy,
    PeopleProviderLimits,
)

FP = PeopleProvider.FIRST_PARTY


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


# --- policy ---------------------------------------------------------------------


def test_default_policy_numbers():
    assert DEFAULT_PEOPLE_POLICY.max_total_requests == 20
    assert DEFAULT_PEOPLE_POLICY.overall_timeout_seconds == 60
    assert FIRST_PARTY_LIMITS.max_requests == 20
    assert FIRST_PARTY_LIMITS.max_people_pages == 6
    assert FIRST_PARTY_LIMITS.first_attempts == 12  # 1 + 1 + 3 + 6 + 1
    assert FIRST_PARTY_LIMITS.min_recollect_interval == timedelta(days=7)
    assert PROBE_PATHS == ("/team", "/about", "/leadership")


def test_policy_refuses_inconsistent_limits():
    with pytest.raises(ValueError, match="first attempts"):
        PeopleProviderLimits(max_requests=10, max_requests_per_host=10)
    with pytest.raises(ValueError, match="probe"):
        PeopleProviderLimits(max_probes=4)
    with pytest.raises(ValueError, match="lease"):
        PeopleProviderLimits(lease_duration=timedelta(seconds=30))
    with pytest.raises(ValueError, match="per_host"):
        PeopleProviderLimits(max_requests_per_host=21)
    with pytest.raises(ValueError, match="ceiling"):
        PeopleCollectionPolicy(max_total_requests=15)
    with pytest.raises(ValueError, match="deadline"):
        PeopleCollectionPolicy(overall_timeout_seconds=40)
    with pytest.raises(ValueError):
        PeopleFetchPolicy(max_decompressed_bytes=1)


def test_fetch_policy_satisfies_fetcher_protocol_shape():
    policy = PeopleFetchPolicy()
    for name in (
        "max_redirects",
        "max_response_bytes",
        "max_decompressed_bytes",
        "connect_timeout_seconds",
        "read_timeout_seconds",
        "write_timeout_seconds",
        "pool_timeout_seconds",
        "max_retries",
    ):
        assert hasattr(policy, name)


# --- budget ---------------------------------------------------------------------


def test_every_attempt_is_charged_to_run_provider_and_host():
    budget = PeopleBudget(DEFAULT_PEOPLE_POLICY, clock=Clock())
    scoped = budget.scope(FP, "WWW.Acme.com.")
    for _ in range(5):
        scoped.consume_request()
    assert budget.requests_made == 5
    assert budget.requests_for_provider(FP) == 5
    assert budget.requests_for_host("acme.com") == 5
    assert budget.requests_for_host("www.acme.com") == 5


def test_run_ceiling_is_hard_and_refusal_changes_nothing():
    budget = PeopleBudget(DEFAULT_PEOPLE_POLICY, clock=Clock())
    scoped = budget.scope(FP, "acme.com")
    for _ in range(20):
        scoped.consume_request()
    with pytest.raises(PeopleBudgetExceededError) as raised:
        scoped.consume_request()
    assert raised.value.code is PeopleFailureCode.BUDGET_EXHAUSTED
    assert raised.value.scope is PeopleBudgetScope.RUN
    assert budget.requests_made == 20
    assert budget.requests_for_host("acme.com") == 20


def test_host_cap_is_checked_per_host():
    limits = replace(FIRST_PARTY_LIMITS, max_requests_per_host=12)
    policy = PeopleCollectionPolicy(providers={FP: limits})
    budget = PeopleBudget(policy, clock=Clock())
    scoped = budget.scope(FP, "acme.com")
    for _ in range(12):
        scoped.consume_request()
    with pytest.raises(PeopleBudgetExceededError) as raised:
        scoped.consume_request()
    assert raised.value.scope is PeopleBudgetScope.HOST
    assert budget.requests_made == 12


def test_deadlines_run_and_provider():
    clock = Clock()
    budget = PeopleBudget(DEFAULT_PEOPLE_POLICY, clock=clock)
    clock.now = 5.0
    scoped = budget.scope(FP, "acme.com")  # provider deadline (50 s) starts here
    clock.now = 56.0  # provider expired at 55, run (60 s) still has time
    with pytest.raises(PeopleBudgetExceededError) as provider_late:
        scoped.consume_request()
    assert provider_late.value.code is PeopleFailureCode.DEADLINE_EXCEEDED
    assert provider_late.value.scope is PeopleBudgetScope.PROVIDER
    clock.now = 61.0
    with pytest.raises(PeopleBudgetExceededError) as run_late:
        scoped.check_deadline()
    assert run_late.value.scope is PeopleBudgetScope.RUN
    assert budget.requests_made == 0


def test_remaining_time_is_the_tighter_of_run_and_provider():
    clock = Clock()
    budget = PeopleBudget(DEFAULT_PEOPLE_POLICY, clock=clock)
    clock.now = 5.0
    scoped = budget.scope(FP, "acme.com")
    clock.now = 20.0
    assert scoped.remaining_time() == pytest.approx(min(60 - 20, 50 - 15))


def test_error_propagates_through_safe_fetcher_unchanged():
    # SafeFetcher converts only BudgetExceededError into FetchError.
    assert not issubclass(PeopleBudgetExceededError, BudgetExceededError)


def test_host_key():
    assert host_key(" WWW.Acme.COM. ") == "acme.com"
    assert host_key("team.acme.com") == "team.acme.com"
