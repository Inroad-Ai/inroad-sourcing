"""Run outcomes (app/domain/signal_outcomes.py). The property under test: a
collection that could not look is never reported as a successful empty
result."""

from __future__ import annotations

import itertools

import pytest

from app.domain.job_board import PersistErrorCode as DbPersistErrorCode
from app.domain.signal_outcomes import (
    RUN_ERROR_MESSAGES,
    CollectionStatus,
    PersistenceOutcome,
    ProviderOutcome,
    ProviderReport,
    ProviderStats,
    RunErrorCode,
    SignalPersistErrorCode,
    SkipReason,
    derive_collection_verdict,
    from_persist_error,
)
from app.domain.signals import SignalFailureCode, SignalProvider

FP = SignalProvider.FIRST_PARTY
GD = SignalProvider.GDELT


def disabled(provider: SignalProvider = GD) -> ProviderReport:
    return ProviderReport(provider=provider, outcome=ProviderOutcome.DISABLED)


def succeeded(provider: SignalProvider = FP, **stats) -> ProviderReport:
    return ProviderReport(
        provider=provider,
        outcome=ProviderOutcome.SUCCEEDED,
        persistence=PersistenceOutcome.PERSISTED,
        stats=ProviderStats(requests_made=4, sources_found=1, sources_read=1, **stats),
    )


def failed(provider: SignalProvider = FP) -> ProviderReport:
    return ProviderReport(
        provider=provider,
        outcome=ProviderOutcome.FAILED,
        failure_code=SignalFailureCode.TIMEOUT,
        stats=ProviderStats(requests_made=1),
    )


def persist_failed(provider: SignalProvider = FP) -> ProviderReport:
    return ProviderReport(
        provider=provider,
        outcome=ProviderOutcome.SUCCEEDED,
        persistence=PersistenceOutcome.PERSIST_FAILED,
        persist_error=SignalPersistErrorCode.LOCK_TIMEOUT,
        stats=ProviderStats(requests_made=3, sources_found=1, sources_read=1, candidates=2),
    )


def skipped(reason: SkipReason, provider: SignalProvider = FP) -> ProviderReport:
    return ProviderReport(provider=provider, outcome=ProviderOutcome.SKIPPED, skip_reason=reason)


def partial(provider: SignalProvider = FP) -> ProviderReport:
    return ProviderReport(
        provider=provider,
        outcome=ProviderOutcome.PARTIAL,
        persistence=PersistenceOutcome.PERSISTED,
        failure_code=SignalFailureCode.BUDGET_EXHAUSTED,
        stats=ProviderStats(requests_made=25, sources_found=3, sources_read=2),
    )


# --- verdicts ---------------------------------------------------------------------


@pytest.mark.parametrize("reports", [[], [disabled(FP), disabled(GD)]])
def test_nothing_enabled_is_a_failed_run(reports):
    verdict = derive_collection_verdict(reports)
    assert verdict.status is CollectionStatus.FAILED
    assert verdict.run_error_code is RunErrorCode.NO_PROVIDERS_ENABLED


def test_disabled_providers_do_not_make_a_run_partial():
    assert derive_collection_verdict([succeeded(FP), disabled(GD)]).status is CollectionStatus.OK


def test_looked_and_found_nothing_is_ok_and_says_it_looked():
    report = succeeded(FP)
    assert report.stats.signals_created == 0
    assert report.stats.sources_read == 1
    assert derive_collection_verdict([report, disabled()]).status is CollectionStatus.OK


def test_no_sources_is_a_usable_answer():
    report = ProviderReport(provider=FP, outcome=ProviderOutcome.NO_SOURCES)
    assert derive_collection_verdict([report, disabled()]).status is CollectionStatus.OK


def test_a_partial_provider_makes_a_partial_run():
    assert derive_collection_verdict([partial(FP), disabled()]).status is CollectionStatus.PARTIAL


def test_one_failed_provider_next_to_a_good_one_is_partial():
    verdict = derive_collection_verdict([succeeded(FP), failed(GD)])
    assert verdict.status is CollectionStatus.PARTIAL
    assert verdict.run_error_code is None


def test_every_provider_failing_is_a_failed_run():
    verdict = derive_collection_verdict([failed(FP), failed(GD)])
    assert verdict.status is CollectionStatus.FAILED
    assert verdict.run_error_code is RunErrorCode.COLLECTION_FAILED


def test_collected_but_not_persisted_is_a_failed_run():
    verdict = derive_collection_verdict([persist_failed(FP), disabled()])
    assert verdict.status is CollectionStatus.FAILED
    assert verdict.run_error_code is RunErrorCode.PERSISTENCE_FAILED


def test_mixed_failures_are_reported_as_collection_failed():
    verdict = derive_collection_verdict([persist_failed(FP), failed(GD)])
    assert verdict.run_error_code is RunErrorCode.COLLECTION_FAILED


def test_recently_collected_counts_as_usable():
    report = skipped(SkipReason.RECENTLY_COLLECTED)
    assert derive_collection_verdict([report, disabled()]).status is CollectionStatus.OK


def test_concurrent_collection_alone_is_not_a_success():
    verdict = derive_collection_verdict([skipped(SkipReason.COLLECTION_IN_PROGRESS), disabled()])
    assert verdict.status is CollectionStatus.FAILED
    assert verdict.run_error_code is RunErrorCode.COLLECTION_IN_PROGRESS


def test_concurrent_collection_next_to_a_good_provider_is_partial():
    reports = [succeeded(GD), skipped(SkipReason.COLLECTION_IN_PROGRESS, FP)]
    assert derive_collection_verdict(reports).status is CollectionStatus.PARTIAL


def test_one_report_per_provider():
    with pytest.raises(ValueError):
        derive_collection_verdict([succeeded(FP), failed(FP)])


def _every_valid_report(provider: SignalProvider) -> list[ProviderReport]:
    reports = []
    for outcome, persistence, skip, code, error in itertools.product(
        ProviderOutcome,
        PersistenceOutcome,
        [None, *SkipReason],
        [None, SignalFailureCode.TIMEOUT],
        [None, SignalPersistErrorCode.DEADLOCK],
    ):
        try:
            reports.append(
                ProviderReport(
                    provider=provider,
                    outcome=outcome,
                    persistence=persistence,
                    skip_reason=skip,
                    failure_code=code,
                    persist_error=error,
                )
            )
        except ValueError:
            continue
    return reports


def test_no_combination_reports_success_without_a_usable_provider():
    """Exhaustive over every valid pair of provider reports."""
    combinations = list(itertools.product(_every_valid_report(FP), _every_valid_report(GD)))
    assert len(combinations) > 50
    for pair in combinations:
        verdict = derive_collection_verdict(pair)
        if verdict.status is not CollectionStatus.FAILED:
            assert any(report.usable for report in pair), pair
            assert verdict.run_error_code is None
        else:
            assert verdict.run_error_code is not None
        if any(r.outcome is not ProviderOutcome.DISABLED and not r.usable for r in pair):
            assert verdict.status is not CollectionStatus.OK, pair


# --- report invariants ------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"outcome": ProviderOutcome.FAILED},  # no failure code
        {"outcome": ProviderOutcome.PARTIAL},  # no failure code
        {"outcome": ProviderOutcome.SUCCEEDED, "failure_code": SignalFailureCode.TIMEOUT},
        {"outcome": ProviderOutcome.SKIPPED},  # no skip reason
        {"outcome": ProviderOutcome.SUCCEEDED, "skip_reason": SkipReason.RECENTLY_COLLECTED},
        {
            "outcome": ProviderOutcome.DISABLED,
            "persistence": PersistenceOutcome.PERSISTED,
        },
        {"outcome": ProviderOutcome.DISABLED, "stats": ProviderStats(requests_made=1)},
        {
            "outcome": ProviderOutcome.SKIPPED,
            "skip_reason": SkipReason.RECENTLY_COLLECTED,
            "stats": ProviderStats(requests_made=2),
        },
        {
            "outcome": ProviderOutcome.FAILED,
            "failure_code": SignalFailureCode.TIMEOUT,
            "persistence": PersistenceOutcome.PERSISTED,
        },
        {"outcome": ProviderOutcome.NO_SOURCES, "stats": ProviderStats(sources_found=1)},
        {"outcome": ProviderOutcome.SUCCEEDED, "persistence": PersistenceOutcome.PERSIST_FAILED},
        {"outcome": ProviderOutcome.SUCCEEDED, "persist_error": SignalPersistErrorCode.DEADLOCK},
    ],
)
def test_inconsistent_reports_are_rejected(kwargs):
    with pytest.raises(ValueError):
        ProviderReport(provider=FP, **kwargs)


def test_stats_cannot_be_negative():
    with pytest.raises(ValueError):
        ProviderStats(items_seen=-1)


def test_every_database_persist_error_maps_to_a_signal_code():
    for code in DbPersistErrorCode:
        assert from_persist_error(code).value == code.value
    assert SignalPersistErrorCode.LEASE_LOST.value == "lease_lost"


def test_every_run_error_code_has_a_generic_public_message():
    assert set(RUN_ERROR_MESSAGES) == set(RunErrorCode)
