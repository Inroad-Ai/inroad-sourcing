"""The single place that decides whether a scan may be trusted to prove
absence. A pure function over facts about the received listing, so every
rule is table-testable with no network.

COMPLETE needs positive proof that the provider's whole visible listing was
received and every entry accounted for. Anything uncertain is INCOMPLETE -
which still refreshes the jobs that were seen but can never advance toward
closing the ones that were not."""

from __future__ import annotations

from dataclasses import dataclass

from app.ats.capabilities import ProviderCapabilities
from app.domain.job_board import JobBoardPolicy, ScanOutcome, ScanReason


@dataclass(frozen=True)
class ListingFacts:
    entries: int  # raw entries received (listed or not)
    missing_ids: int  # entries with no usable identifier
    duplicate_ids: int
    dropped_malformed: int  # identified, but failed field normalization
    over_cap: bool  # more entries than max_jobs_per_board
    paginated: bool
    end_proven: bool  # an explicit end-of-list marker was reached
    declared_total: int | None  # a total the provider reported, if any
    interrupted: ScanReason | None = None  # a later page failed / deadline hit


def classify_scan(
    facts: ListingFacts, caps: ProviderCapabilities, policy: JobBoardPolicy
) -> tuple[ScanOutcome, ScanReason | None]:
    reason = _incompleteness_reason(facts, caps, policy)
    if reason is None:
        return ScanOutcome.COMPLETE, None
    return ScanOutcome.INCOMPLETE, reason


def _incompleteness_reason(
    facts: ListingFacts, caps: ProviderCapabilities, policy: JobBoardPolicy
) -> ScanReason | None:
    if facts.interrupted is not None:
        return facts.interrupted
    if facts.missing_ids:
        return ScanReason.MISSING_IDENTIFIER
    if facts.duplicate_ids:
        return ScanReason.DUPLICATE_IDENTIFIER
    if facts.over_cap:
        return ScanReason.JOBS_CAP_REACHED
    if facts.paginated and not facts.end_proven:
        return ScanReason.PAGE_LIMIT_REACHED
    if facts.dropped_malformed > max(
        policy.max_dropped_malformed_floor,
        int(policy.max_dropped_malformed_ratio * facts.entries),
    ):
        return ScanReason.SCHEMA_DRIFT
    if facts.declared_total is not None and facts.declared_total != facts.entries:
        return ScanReason.TOTAL_MISMATCH
    if not _listing_shape_verified(facts, caps):
        return ScanReason.UNVERIFIED_PROVIDER_BEHAVIOR
    if facts.entries == 0 and not caps.empty_listing_authoritative:
        return ScanReason.EMPTY_LISTING_UNVERIFIED
    return None


def _listing_shape_verified(facts: ListingFacts, caps: ProviderCapabilities) -> bool:
    """Is it known that this kind of listing, as received, is the whole
    board?"""
    if facts.paginated:
        return caps.end_of_list_by_empty_page
    if facts.declared_total is not None and caps.total_field_verified:
        return True  # equality with the entries was checked above
    return caps.single_response_complete
