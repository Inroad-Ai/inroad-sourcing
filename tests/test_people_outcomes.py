"""Provider and run outcomes (DESIGN.md 10.2): a failed collection is never
a successful empty result, and stats can carry no personal data."""

from __future__ import annotations

import dataclasses
import typing

import pytest

from app.domain.job_board import PersistErrorCode
from app.domain.people import PeopleProvider
from app.domain.people_outcomes import (
    RUN_ERROR_MESSAGES,
    PeopleCollectionStatus,
    PeopleFailureCode,
    PeoplePersistenceOutcome,
    PeoplePersistErrorCode,
    PeopleProviderOutcome,
    PeopleProviderReport,
    PeopleProviderStats,
    PeopleRunErrorCode,
    PeopleSkipReason,
    derive_people_verdict,
    failure_code_for_fetch,
    failure_code_for_status,
    from_persist_error,
    robots_failure_for_status,
)
from app.domain.website_discovery import DiscoveryFailureReason

FP = PeopleProvider.FIRST_PARTY
OUT = PeopleProviderOutcome
P = PeoplePersistenceOutcome


def report(outcome, **kwargs):
    stats = kwargs.pop("stats", None)
    if stats is None and outcome in (OUT.SUCCEEDED, OUT.PARTIAL, OUT.FAILED):
        stats = PeopleProviderStats(requests_made=3, pages_found=1, pages_read=1)
    return PeopleProviderReport(FP, outcome, stats=stats or PeopleProviderStats(), **kwargs)


def test_fetch_mapping_is_total():
    for reason in DiscoveryFailureReason:
        assert isinstance(failure_code_for_fetch(reason), PeopleFailureCode)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (404, PeopleFailureCode.NOT_FOUND),
        (410, PeopleFailureCode.NOT_FOUND),
        (429, PeopleFailureCode.RATE_LIMITED),
        (500, PeopleFailureCode.PROVIDER_UNAVAILABLE),
        (503, PeopleFailureCode.PROVIDER_UNAVAILABLE),
        (403, PeopleFailureCode.UNEXPECTED_STATUS),
        (301, PeopleFailureCode.UNEXPECTED_STATUS),
    ],
)
def test_status_mapping(status, code):
    assert failure_code_for_status(status) is code


@pytest.mark.parametrize(
    ("status", "blocked"),
    [(200, False), (404, False), (403, False), (429, True), (500, True), (503, True), (None, True)],
)
def test_robots_rfc9309_semantics(status, blocked):
    result = robots_failure_for_status(status)
    assert (result is PeopleFailureCode.ROBOTS_UNAVAILABLE) is blocked


def test_persist_error_codes_mirror_one_to_one():
    for code in PersistErrorCode:
        assert from_persist_error(code).value == code.value
    assert PeoplePersistErrorCode.LEASE_LOST.value == "lease_lost"


def test_every_run_error_has_a_generic_message():
    assert set(RUN_ERROR_MESSAGES) == set(PeopleRunErrorCode)
    for message in RUN_ERROR_MESSAGES.values():
        assert "{" not in message and "Traceback" not in message


# --- report invariants -----------------------------------------------------------


def test_report_invariants():
    with pytest.raises(ValueError):
        report(OUT.SKIPPED)
    with pytest.raises(ValueError):
        report(OUT.FAILED)
    with pytest.raises(ValueError):
        report(OUT.SUCCEEDED, failure_code=PeopleFailureCode.TIMEOUT)
    with pytest.raises(ValueError):
        report(OUT.DISABLED, stats=PeopleProviderStats(requests_made=1))
    with pytest.raises(ValueError):
        report(OUT.FAILED, failure_code=PeopleFailureCode.TIMEOUT, persistence=P.PERSISTED)
    with pytest.raises(ValueError):
        report(OUT.NO_SOURCES, stats=PeopleProviderStats(pages_found=1))
    with pytest.raises(ValueError, match="actually read"):
        report(OUT.SUCCEEDED, stats=PeopleProviderStats(requests_made=2))
    with pytest.raises(ValueError):
        report(OUT.SUCCEEDED, persistence=P.PERSIST_FAILED)


def test_succeeded_with_zero_people_is_valid_and_distinct_from_no_sources():
    found_nobody = report(OUT.SUCCEEDED, persistence=P.PERSISTED)
    assert found_nobody.stats.people_accepted == 0
    assert found_nobody.usable
    no_page = report(OUT.NO_SOURCES, stats=PeopleProviderStats(requests_made=5))
    assert no_page.outcome is not found_nobody.outcome


def test_stats_hold_counts_and_codes_only():
    hints = typing.get_type_hints(PeopleProviderStats)
    for item in dataclasses.fields(PeopleProviderStats):
        if item.name == "limits_hit":
            assert hints[item.name] == list[PeopleFailureCode]
        else:
            assert hints[item.name] is int, item.name
    with pytest.raises(ValueError):
        PeopleProviderStats(limits_hit=["Jane Doe"])
    with pytest.raises(ValueError):
        PeopleProviderStats(pages_read=-1)


# --- verdicts ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("built", "status", "code"),
    [
        (
            lambda: report(OUT.DISABLED),
            PeopleCollectionStatus.FAILED,
            PeopleRunErrorCode.NO_PROVIDERS_ENABLED,
        ),
        (lambda: report(OUT.SUCCEEDED, persistence=P.PERSISTED), PeopleCollectionStatus.OK, None),
        (lambda: report(OUT.NO_SOURCES, persistence=P.PERSISTED), PeopleCollectionStatus.OK, None),
        (
            lambda: report(
                OUT.PARTIAL,
                failure_code=PeopleFailureCode.BUDGET_EXHAUSTED,
                persistence=P.PERSISTED,
            ),
            PeopleCollectionStatus.PARTIAL,
            None,
        ),
        (
            lambda: report(OUT.SKIPPED, skip_reason=PeopleSkipReason.RECENTLY_COLLECTED),
            PeopleCollectionStatus.OK,
            None,
        ),
        (
            lambda: report(OUT.SKIPPED, skip_reason=PeopleSkipReason.COLLECTION_IN_PROGRESS),
            PeopleCollectionStatus.FAILED,
            PeopleRunErrorCode.COLLECTION_IN_PROGRESS,
        ),
        (
            lambda: report(OUT.FAILED, failure_code=PeopleFailureCode.ROBOTS_UNAVAILABLE),
            PeopleCollectionStatus.FAILED,
            PeopleRunErrorCode.COLLECTION_FAILED,
        ),
        (
            lambda: report(OUT.FAILED, failure_code=PeopleFailureCode.SUPPRESSION_UNAVAILABLE),
            PeopleCollectionStatus.FAILED,
            PeopleRunErrorCode.SUPPRESSION_UNAVAILABLE,
        ),
        (
            lambda: report(
                OUT.SUCCEEDED,
                persistence=P.PERSIST_FAILED,
                persist_error=PeoplePersistErrorCode.LEASE_LOST,
            ),
            PeopleCollectionStatus.FAILED,
            PeopleRunErrorCode.PERSISTENCE_FAILED,
        ),
    ],
)
def test_verdicts(built, status, code):
    verdict = derive_people_verdict([built()])
    assert verdict.status is status
    assert verdict.run_error_code is code


def test_one_report_per_provider():
    with pytest.raises(ValueError):
        derive_people_verdict([report(OUT.DISABLED), report(OUT.DISABLED)])


def test_recorded_outcomes_the_api_maps_to_user_states_are_pinned():
    # inroad-api reads Coverage.last_attempt_outcome by these exact strings:
    # "no_sources" (no page found) vs "succeeded" (pages read; zero people
    # means nobody listed). Renaming any of them breaks that mapping.
    from app.models.people_collection_state import RECORDED_OUTCOMES

    assert set(RECORDED_OUTCOMES) == {"succeeded", "no_sources", "partial", "failed"}
    assert OUT.NO_SOURCES.value == "no_sources" and OUT.SUCCEEDED.value == "succeeded"
