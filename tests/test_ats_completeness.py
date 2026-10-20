"""classify_scan: COMPLETE only with positive proof; every uncertainty is
INCOMPLETE, which can never advance a job toward closure."""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.ats.capabilities import CAPABILITIES, ProviderCapabilities
from app.ats.completeness import ListingFacts, classify_scan
from app.domain.job_board import DEFAULT_JOB_BOARD_POLICY, JobProvider, ScanOutcome, ScanReason
from tests.ats_helpers import VERIFIED

POLICY = DEFAULT_JOB_BOARD_POLICY


def facts(**overrides) -> ListingFacts:
    base = ListingFacts(
        entries=10,
        missing_ids=0,
        duplicate_ids=0,
        dropped_malformed=0,
        over_cap=False,
        paginated=False,
        end_proven=True,
        declared_total=None,
    )
    return replace(base, **overrides)


def test_production_defaults_never_prove_completeness():
    """Nothing is verified at ship time, so no scan can close a job."""
    for provider, caps in CAPABILITIES.items():
        assert caps == ProviderCapabilities(), provider
        for f in (facts(), facts(declared_total=10), facts(paginated=True), facts(entries=0)):
            outcome, reason = classify_scan(f, caps, POLICY)
            assert outcome is ScanOutcome.INCOMPLETE, (provider, f)
            assert reason is not None
    assert set(CAPABILITIES) == set(JobProvider)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"interrupted": ScanReason.TIMEOUT}, ScanReason.TIMEOUT),
        ({"missing_ids": 1}, ScanReason.MISSING_IDENTIFIER),
        ({"duplicate_ids": 1}, ScanReason.DUPLICATE_IDENTIFIER),
        ({"over_cap": True}, ScanReason.JOBS_CAP_REACHED),
        ({"paginated": True, "end_proven": False}, ScanReason.PAGE_LIMIT_REACHED),
        ({"dropped_malformed": 6}, ScanReason.SCHEMA_DRIFT),
        ({"declared_total": 11}, ScanReason.TOTAL_MISMATCH),
        ({"declared_total": 9}, ScanReason.TOTAL_MISMATCH),
    ],
)
def test_anomalies_are_incomplete_even_when_everything_is_verified(overrides, reason):
    assert classify_scan(facts(**overrides), VERIFIED, POLICY) == (ScanOutcome.INCOMPLETE, reason)


def test_verified_single_response_is_complete():
    assert classify_scan(facts(), VERIFIED, POLICY) == (ScanOutcome.COMPLETE, None)


def test_matching_total_is_complete_when_total_is_verified():
    caps = ProviderCapabilities(total_field_verified=True)
    assert classify_scan(facts(declared_total=10), caps, POLICY)[0] is ScanOutcome.COMPLETE


def test_matching_total_is_not_enough_while_total_is_unverified():
    outcome, reason = classify_scan(facts(declared_total=10), ProviderCapabilities(), POLICY)
    assert (outcome, reason) == (ScanOutcome.INCOMPLETE, ScanReason.UNVERIFIED_PROVIDER_BEHAVIOR)


def test_paginated_listing_needs_verified_end_of_list_behavior():
    paginated = facts(paginated=True, end_proven=True)
    assert classify_scan(paginated, ProviderCapabilities(), POLICY)[1] is (
        ScanReason.UNVERIFIED_PROVIDER_BEHAVIOR
    )
    caps = ProviderCapabilities(end_of_list_by_empty_page=True, empty_listing_authoritative=True)
    assert classify_scan(paginated, caps, POLICY)[0] is ScanOutcome.COMPLETE


def test_empty_listing_needs_authoritative_empty():
    caps = ProviderCapabilities(single_response_complete=True)
    assert classify_scan(facts(entries=0), caps, POLICY) == (
        ScanOutcome.INCOMPLETE,
        ScanReason.EMPTY_LISTING_UNVERIFIED,
    )
    assert classify_scan(facts(entries=0), VERIFIED, POLICY)[0] is ScanOutcome.COMPLETE


def test_small_malformed_counts_are_tolerated_large_ones_are_drift():
    assert classify_scan(facts(entries=100, dropped_malformed=10), VERIFIED, POLICY)[0] is (
        ScanOutcome.COMPLETE
    )
    assert classify_scan(facts(entries=100, dropped_malformed=11), VERIFIED, POLICY)[1] is (
        ScanReason.SCHEMA_DRIFT
    )
    assert classify_scan(facts(entries=3, dropped_malformed=3), VERIFIED, POLICY)[0] is (
        ScanOutcome.COMPLETE
    )
