"""Collection policies and the rate-gate decision
(app/domain/signal_policy.py). decide_rate_gate is the specification the
Stage 4 Redis script must match."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from app.domain.signal_policy import (
    DEFAULT_SIGNAL_POLICY,
    FIRST_PARTY_LIMITS,
    GDELT_LIMITS,
    SIGNAL_DISCOVERY_POLICY,
    RateGatePolicy,
    SignalCollectionPolicy,
    SignalFetchPolicy,
    cooldown_until,
    decide_rate_gate,
)
from app.domain.signals import (
    COMPANY_RUN_PROVIDERS,
    EXPERIMENTAL_PROVIDERS,
    SignalFailureCode,
    SignalProvider,
)
from app.domain.website_discovery import DEFAULT_POLICY as DEFAULT_DISCOVERY_POLICY
from app.net.fetcher import SafeFetcher
from tests.mock_transport import StreamingMockTransport, streaming_response

GATE = RateGatePolicy(
    min_interval=timedelta(seconds=6),
    max_wait=timedelta(seconds=15),
    cooldown_after_rate_limited=timedelta(minutes=15),
)


# --- defaults ---------------------------------------------------------------------


def test_every_company_run_provider_has_limits_within_the_run():
    policy = DEFAULT_SIGNAL_POLICY
    assert set(policy.providers) == COMPANY_RUN_PROVIDERS
    for limits in policy.providers.values():
        assert limits.max_requests <= policy.max_total_requests
        assert limits.deadline_seconds <= policy.overall_timeout_seconds


def test_gdelt_is_experimental_paced_and_never_fetches_articles():
    assert SignalProvider.GDELT in EXPERIMENTAL_PROVIDERS
    assert GDELT_LIMITS.max_item_fetches == 0
    assert GDELT_LIMITS.rate_gate is not None
    assert GDELT_LIMITS.rate_gate.min_interval >= timedelta(seconds=5)


def test_first_party_is_bounded_per_host_and_not_globally_gated():
    assert FIRST_PARTY_LIMITS.rate_gate is None
    assert FIRST_PARTY_LIMITS.max_requests_per_host <= FIRST_PARTY_LIMITS.max_requests


def test_recollection_is_at_most_daily():
    for limits in DEFAULT_SIGNAL_POLICY.providers.values():
        assert limits.min_recollect_interval >= timedelta(hours=24)


def test_signal_discovery_fallback_is_smaller_than_research_discovery():
    assert SIGNAL_DISCOVERY_POLICY.max_total_requests < DEFAULT_DISCOVERY_POLICY.max_total_requests
    assert SIGNAL_DISCOVERY_POLICY.max_sitemaps < DEFAULT_DISCOVERY_POLICY.max_sitemaps
    assert (
        SIGNAL_DISCOVERY_POLICY.overall_timeout_seconds
        < DEFAULT_DISCOVERY_POLICY.overall_timeout_seconds
    )


def test_the_run_ceiling_is_the_worst_case_and_covers_the_discovery_fallback():
    """No request happens outside max_total_requests: the fallback is
    reserved from the first-party allowance, which fits inside the run."""
    policy = DEFAULT_SIGNAL_POLICY
    assert policy.max_total_requests == 40
    assert policy.discovery_fallback is SIGNAL_DISCOVERY_POLICY
    assert SIGNAL_DISCOVERY_POLICY.max_total_requests < FIRST_PARTY_LIMITS.max_requests_per_host
    assert FIRST_PARTY_LIMITS.max_requests + GDELT_LIMITS.max_requests <= policy.max_total_requests


@pytest.mark.parametrize(
    "fallback",
    [
        {"max_total_requests": 37},  # would leave nothing to collect with
        {"overall_timeout_seconds": 60.0},  # would outlive the first-party deadline
    ],
)
def test_discovery_fallback_must_fit_inside_the_first_party_allowance(fallback):
    with pytest.raises(ValueError):
        SignalCollectionPolicy(discovery_fallback=replace(SIGNAL_DISCOVERY_POLICY, **fallback))


def test_providers_mapping_cannot_be_mutated():
    with pytest.raises(TypeError):
        DEFAULT_SIGNAL_POLICY.providers[SignalProvider.GDELT] = FIRST_PARTY_LIMITS  # type: ignore[index]


async def test_fetch_policy_is_usable_by_safe_fetcher():
    transport = StreamingMockTransport(lambda request: streaming_response(200))
    fetcher = SafeFetcher(DEFAULT_SIGNAL_POLICY.fetch, transport=transport)
    await fetcher.aclose()


# --- validation ------------------------------------------------------------------------


def test_run_must_define_limits_for_every_provider():
    with pytest.raises(ValueError):
        SignalCollectionPolicy(providers={SignalProvider.FIRST_PARTY: FIRST_PARTY_LIMITS})


def test_a_feed_provider_has_no_place_in_a_company_run():
    assert SignalProvider.HN_HIRING not in COMPANY_RUN_PROVIDERS
    providers = {**DEFAULT_SIGNAL_POLICY.providers, SignalProvider.HN_HIRING: FIRST_PARTY_LIMITS}
    with pytest.raises(ValueError, match="not collected by a company run"):
        SignalCollectionPolicy(providers=providers)


def test_provider_cannot_exceed_the_run_request_limit():
    with pytest.raises(ValueError):
        SignalCollectionPolicy(max_total_requests=36)


def test_provider_cannot_outlive_the_run():
    with pytest.raises(ValueError):
        SignalCollectionPolicy(overall_timeout_seconds=30.0)


@pytest.mark.parametrize(
    "changes",
    [
        {"max_requests_per_host": 38},
        {"max_requests_per_host": 0},
        {"max_requests": 0},
        {"max_item_fetches": -1},
        {"deadline_seconds": 0},
        {"lease_duration": timedelta(seconds=60)},  # must outlive the deadline
        {"lookback": timedelta(0)},
    ],
)
def test_invalid_provider_limits_are_rejected(changes):
    with pytest.raises(ValueError):
        replace(FIRST_PARTY_LIMITS, **changes)


def test_decompressed_cap_cannot_be_below_compressed_cap():
    with pytest.raises(ValueError):
        SignalFetchPolicy(max_response_bytes=10, max_decompressed_bytes=5)


@pytest.mark.parametrize(
    "changes",
    [
        {"min_interval": timedelta(0)},
        {"max_wait": timedelta(seconds=-1)},
        {"cooldown_after_rate_limited": timedelta(0)},
    ],
)
def test_invalid_rate_gate_policy_is_rejected(changes):
    with pytest.raises(ValueError):
        replace(GATE, **changes)


# --- rate gate -----------------------------------------------------------------------------


def test_first_request_goes_immediately_and_reserves_the_next_slot():
    decision = decide_rate_gate(
        now_ms=1_000, next_free_ms=None, cooldown_until_ms=None, policy=GATE
    )
    assert decision.allowed is True
    assert decision.wait_ms == 0
    assert decision.next_free_ms == 7_000


def test_next_caller_waits_for_its_slot():
    decision = decide_rate_gate(
        now_ms=2_000, next_free_ms=7_000, cooldown_until_ms=None, policy=GATE
    )
    assert decision.allowed is True
    assert decision.wait_ms == 5_000
    assert decision.next_free_ms == 13_000


def test_a_slot_in_the_past_does_not_bank_credit():
    decision = decide_rate_gate(
        now_ms=60_000, next_free_ms=7_000, cooldown_until_ms=None, policy=GATE
    )
    assert decision.wait_ms == 0
    assert decision.next_free_ms == 66_000


def test_a_wait_longer_than_max_wait_is_denied_without_reserving():
    decision = decide_rate_gate(now_ms=0, next_free_ms=15_001, cooldown_until_ms=None, policy=GATE)
    assert decision.allowed is False
    assert decision.denial is SignalFailureCode.RATE_LIMITED
    assert decision.next_free_ms is None


def test_wait_exactly_max_wait_is_allowed():
    decision = decide_rate_gate(now_ms=0, next_free_ms=15_000, cooldown_until_ms=None, policy=GATE)
    assert decision.allowed is True
    assert decision.wait_ms == 15_000


def test_cooldown_denies_every_caller_until_it_ends():
    until = cooldown_until(10_000, GATE)
    assert until == 10_000 + 15 * 60 * 1000
    during = decide_rate_gate(
        now_ms=until - 1, next_free_ms=None, cooldown_until_ms=until, policy=GATE
    )
    assert during.allowed is False
    assert during.denial is SignalFailureCode.RATE_LIMITED
    after = decide_rate_gate(now_ms=until, next_free_ms=None, cooldown_until_ms=until, policy=GATE)
    assert after.allowed is True


def test_a_burst_of_workers_is_spaced_and_the_overflow_is_denied():
    """Ten workers arrive at the same instant: those that fit within
    max_wait are spaced exactly min_interval apart, the rest fail fast."""
    next_free = None
    send_times = []
    denied = 0
    for _ in range(10):
        decision = decide_rate_gate(
            now_ms=0, next_free_ms=next_free, cooldown_until_ms=None, policy=GATE
        )
        if not decision.allowed:
            denied += 1
            continue
        send_times.append(decision.wait_ms)
        next_free = decision.next_free_ms
    assert send_times == [0, 6_000, 12_000]
    assert denied == 7
