"""Run and provider outcomes for people collection (PR #8). Pure. See
docs/people/DESIGN.md section 10.2.

Same rules as PR #7's signal_outcomes, kept in a parallel module (D7):
a failed collection is never a successful empty result, and "looked,
found nobody" (succeeded with zero people) is distinct from "found no
page to look at" (no_sources) and from "could not look" (failed).
Stats are counts and codes only - a test asserts no field can carry a
name, title or contact value."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from app.domain.job_board import PersistErrorCode
from app.domain.people import PeopleProvider
from app.domain.website_discovery import DiscoveryFailureReason


class PeopleFailureCode(StrEnum):
    UNSAFE_URL = "unsafe_url"
    REDIRECT_REJECTED = "redirect_rejected"
    RESPONSE_TOO_LARGE = "response_too_large"
    UNSUPPORTED_CONTENT = "unsupported_content"
    TIMEOUT = "timeout"
    NETWORK_ERROR = "network_error"
    NOT_FOUND = "not_found"
    # The company site's own 429 - there is no rate gate for people.
    RATE_LIMITED = "rate_limited"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    UNEXPECTED_STATUS = "unexpected_status"
    ROBOTS_DISALLOWED = "robots_disallowed"
    ROBOTS_UNAVAILABLE = "robots_unavailable"
    MALFORMED_CONTENT = "malformed_content"
    BUDGET_EXHAUSTED = "budget_exhausted"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    ITEM_LIMIT_REACHED = "item_limit_reached"
    # No usable homepage: the current site could not be established.
    IDENTITY_UNAVAILABLE = "identity_unavailable"
    SUPPRESSION_UNAVAILABLE = "suppression_unavailable"
    PERSIST_FAILED = "persist_failed"
    UNEXPECTED_ERROR = "unexpected_error"


# Total over DiscoveryFailureReason (a test enforces it): SafeFetcher reports
# in that vocabulary.
_FETCH_FAILURE_CODES: dict[DiscoveryFailureReason, PeopleFailureCode] = {
    DiscoveryFailureReason.INVALID_URL: PeopleFailureCode.UNSAFE_URL,
    DiscoveryFailureReason.UNSAFE_URL: PeopleFailureCode.UNSAFE_URL,
    DiscoveryFailureReason.DNS_FAILURE: PeopleFailureCode.NETWORK_ERROR,
    DiscoveryFailureReason.CONNECT_TIMEOUT: PeopleFailureCode.TIMEOUT,
    DiscoveryFailureReason.READ_TIMEOUT: PeopleFailureCode.TIMEOUT,
    DiscoveryFailureReason.REDIRECT_REJECTED: PeopleFailureCode.REDIRECT_REJECTED,
    DiscoveryFailureReason.TOO_MANY_REDIRECTS: PeopleFailureCode.REDIRECT_REJECTED,
    DiscoveryFailureReason.RESPONSE_TOO_LARGE: PeopleFailureCode.RESPONSE_TOO_LARGE,
    DiscoveryFailureReason.UNSUPPORTED_CONTENT: PeopleFailureCode.UNSUPPORTED_CONTENT,
    DiscoveryFailureReason.MALFORMED_HTML: PeopleFailureCode.MALFORMED_CONTENT,
    DiscoveryFailureReason.MALFORMED_ROBOTS: PeopleFailureCode.MALFORMED_CONTENT,
    DiscoveryFailureReason.ROBOTS_DISALLOWED: PeopleFailureCode.ROBOTS_DISALLOWED,
    DiscoveryFailureReason.ROBOTS_UNAVAILABLE: PeopleFailureCode.ROBOTS_UNAVAILABLE,
    DiscoveryFailureReason.MALFORMED_SITEMAP: PeopleFailureCode.MALFORMED_CONTENT,
    DiscoveryFailureReason.SITEMAP_LIMIT_REACHED: PeopleFailureCode.ITEM_LIMIT_REACHED,
    DiscoveryFailureReason.DISCOVERY_BUDGET_EXHAUSTED: PeopleFailureCode.BUDGET_EXHAUSTED,
}


def failure_code_for_fetch(reason: DiscoveryFailureReason) -> PeopleFailureCode:
    return _FETCH_FAILURE_CODES[reason]


def failure_code_for_status(status_code: int) -> PeopleFailureCode:
    if status_code in (404, 410):
        return PeopleFailureCode.NOT_FOUND
    if status_code == 429:
        return PeopleFailureCode.RATE_LIMITED
    if status_code >= 500:
        return PeopleFailureCode.PROVIDER_UNAVAILABLE
    return PeopleFailureCode.UNEXPECTED_STATUS


def robots_failure_for_status(status_code: int | None) -> PeopleFailureCode | None:
    """RFC 9309 for robots.txt (DESIGN.md 6.1): 2xx and 4xx (other than 429)
    allow collection under what the file says or no restrictions; 5xx, 429
    or no response (None) mean complete disallow for this run."""
    if status_code is None or status_code == 429 or status_code >= 500:
        return PeopleFailureCode.ROBOTS_UNAVAILABLE
    return None


class PeopleProviderOutcome(StrEnum):
    DISABLED = "disabled"
    SKIPPED = "skipped"
    NO_SOURCES = "no_sources"  # no candidate page passed revalidation
    SUCCEEDED = "succeeded"  # every page found was read (zero people is allowed)
    PARTIAL = "partial"
    FAILED = "failed"


class PeopleSkipReason(StrEnum):
    RECENTLY_COLLECTED = "recently_collected"
    COLLECTION_IN_PROGRESS = "collection_in_progress"


class PeoplePersistenceOutcome(StrEnum):
    NOT_ATTEMPTED = "not_attempted"
    PERSISTED = "persisted"
    PERSIST_FAILED = "persist_failed"


class PeoplePersistErrorCode(StrEnum):
    """Database codes mirror PersistErrorCode one-to-one; LEASE_LOST means
    the batch was fenced out."""

    LOCK_TIMEOUT = "lock_timeout"
    STATEMENT_TIMEOUT = "statement_timeout"
    DEADLOCK = "deadlock"
    POOL_TIMEOUT = "pool_timeout"
    CONNECTION_ERROR = "connection_error"
    DATABASE_ERROR = "database_error"
    UNEXPECTED_ERROR = "unexpected_error"
    LEASE_LOST = "lease_lost"
    # The keyring could not evaluate the ledger (fail closed, nothing written).
    SUPPRESSION_UNAVAILABLE = "suppression_unavailable"
    # The batch's observation is older than the retention ceiling: writing it
    # would recreate data retention already removed (or is about to).
    STALE_OBSERVATION = "stale_observation"


def from_persist_error(code: PersistErrorCode) -> PeoplePersistErrorCode:
    return PeoplePersistErrorCode(code.value)


class PeopleCollectionStatus(StrEnum):
    OK = "ok"
    PARTIAL = "partial"
    FAILED = "failed"


class PeopleRunErrorCode(StrEnum):
    NO_PROVIDERS_ENABLED = "no_providers_enabled"
    COLLECTION_FAILED = "collection_failed"
    PERSISTENCE_FAILED = "persistence_failed"
    COLLECTION_IN_PROGRESS = "collection_in_progress"
    COLLECTION_DISABLED = "collection_disabled"
    DISPATCH_FAILED = "dispatch_failed"
    RUN_ABANDONED = "run_abandoned"
    # The domain opted out: nothing was requested, not even robots.txt.
    DOMAIN_SUPPRESSED = "domain_suppressed"
    # The suppression keyring is missing or lacks a version in use.
    SUPPRESSION_UNAVAILABLE = "suppression_unavailable"
    UNEXPECTED_ERROR = "unexpected_error"


RUN_ERROR_MESSAGES: dict[PeopleRunErrorCode, str] = {
    PeopleRunErrorCode.NO_PROVIDERS_ENABLED: "No people provider is enabled.",
    PeopleRunErrorCode.COLLECTION_FAILED: "People collection failed for every enabled provider.",
    PeopleRunErrorCode.PERSISTENCE_FAILED: "Collected people data could not be saved.",
    PeopleRunErrorCode.COLLECTION_IN_PROGRESS: (
        "Another run is already collecting for this company."
    ),
    PeopleRunErrorCode.COLLECTION_DISABLED: "People collection is disabled.",
    PeopleRunErrorCode.DISPATCH_FAILED: "The people job could not be queued.",
    PeopleRunErrorCode.RUN_ABANDONED: "The people job did not finish after repeated attempts.",
    PeopleRunErrorCode.DOMAIN_SUPPRESSED: "This company has opted out of collection.",
    PeopleRunErrorCode.SUPPRESSION_UNAVAILABLE: "Collection is unavailable right now.",
    PeopleRunErrorCode.UNEXPECTED_ERROR: "The people job failed unexpectedly.",
}


@dataclass
class PeopleProviderStats:
    """Counts and codes only. Every field is an int except limits_hit."""

    requests_made: int = 0
    pages_found: int = 0
    pages_rejected_scope: int = 0
    pages_read: int = 0
    pages_skipped_by_directive: int = 0
    people_candidates: int = 0
    people_accepted: int = 0
    names_rejected: int = 0
    titles_rejected: int = 0
    ambiguous_identity: int = 0
    identity_conflict_existing: int = 0
    channels_accepted: int = 0
    channels_refused_protected: int = 0
    channels_refused_personal_domain: int = 0
    channels_shared: int = 0
    # A personal company-domain address outside any person's card.
    channels_unattributed: int = 0
    # Person channels dropped because their page also held an ambiguous name.
    channels_dropped_ambiguous_page: int = 0
    pages_failed: int = 0
    # Stage 4 completeness of the pages read (app/people/extract.PageCompleteness).
    pages_confident: int = 0
    pages_truncated: int = 0
    pages_unsupported_layout: int = 0
    pages_zero_accepted: int = 0
    pages_ambiguous: int = 0
    # The parser raised on the page (a bug or pathological markup): no
    # observation from it, and the run is partial.
    pages_extraction_failed: int = 0
    suppressed: int = 0
    limits_hit: list[PeopleFailureCode] = field(default_factory=list)

    def __post_init__(self) -> None:
        for name, value in vars(self).items():
            if isinstance(value, int) and value < 0:
                raise ValueError(f"{name} must not be negative")
        if not all(isinstance(code, PeopleFailureCode) for code in self.limits_hit):
            raise ValueError("limits_hit holds failure codes only")


@dataclass(frozen=True)
class PeopleProviderReport:
    provider: PeopleProvider
    outcome: PeopleProviderOutcome
    persistence: PeoplePersistenceOutcome = PeoplePersistenceOutcome.NOT_ATTEMPTED
    failure_code: PeopleFailureCode | None = None
    skip_reason: PeopleSkipReason | None = None
    persist_error: PeoplePersistErrorCode | None = None
    stats: PeopleProviderStats = field(default_factory=PeopleProviderStats)

    def __post_init__(self) -> None:
        outcome = self.outcome
        not_run = outcome in (PeopleProviderOutcome.DISABLED, PeopleProviderOutcome.SKIPPED)
        if (outcome is PeopleProviderOutcome.SKIPPED) != (self.skip_reason is not None):
            raise ValueError("a skip reason is required for, and only for, a skipped provider")
        needs_code = outcome in (PeopleProviderOutcome.FAILED, PeopleProviderOutcome.PARTIAL)
        if needs_code != (self.failure_code is not None):
            raise ValueError("failed and partial outcomes need a failure code; others must not")
        if not_run and (
            self.stats.requests_made
            or self.persistence is not PeoplePersistenceOutcome.NOT_ATTEMPTED
        ):
            raise ValueError("a provider that did not run made no requests and persisted nothing")
        if (
            outcome is PeopleProviderOutcome.FAILED
            and self.persistence is PeoplePersistenceOutcome.PERSISTED
        ):
            raise ValueError("a failed collection has nothing usable to persist")
        if outcome is PeopleProviderOutcome.NO_SOURCES and (
            self.stats.pages_found or self.stats.pages_read
        ):
            raise ValueError("no_sources means zero pages were found")
        if outcome is PeopleProviderOutcome.SUCCEEDED and self.stats.pages_read == 0:
            raise ValueError("succeeded means pages were actually read")
        if (self.persistence is PeoplePersistenceOutcome.PERSIST_FAILED) != (
            self.persist_error is not None
        ):
            raise ValueError("a persist error goes with, and only with, persist_failed")

    @property
    def usable(self) -> bool:
        if self.outcome is PeopleProviderOutcome.SKIPPED:
            return self.skip_reason is PeopleSkipReason.RECENTLY_COLLECTED
        if self.outcome in (
            PeopleProviderOutcome.SUCCEEDED,
            PeopleProviderOutcome.NO_SOURCES,
            PeopleProviderOutcome.PARTIAL,
        ):
            return self.persistence is not PeoplePersistenceOutcome.PERSIST_FAILED
        return False


@dataclass(frozen=True)
class PeopleCollectionVerdict:
    status: PeopleCollectionStatus
    run_error_code: PeopleRunErrorCode | None = None


def derive_people_verdict(reports: Sequence[PeopleProviderReport]) -> PeopleCollectionVerdict:
    providers = [report.provider for report in reports]
    if len(set(providers)) != len(providers):
        raise ValueError("one report per provider")
    enabled = [r for r in reports if r.outcome is not PeopleProviderOutcome.DISABLED]
    if not enabled:
        return _failed(PeopleRunErrorCode.NO_PROVIDERS_ENABLED)
    usable = [r for r in enabled if r.usable]
    if not usable:
        return _failed(_failure_code(enabled))
    if len(usable) == len(enabled) and all(
        r.outcome is not PeopleProviderOutcome.PARTIAL for r in usable
    ):
        return PeopleCollectionVerdict(PeopleCollectionStatus.OK)
    return PeopleCollectionVerdict(PeopleCollectionStatus.PARTIAL)


def _failure_code(enabled: Sequence[PeopleProviderReport]) -> PeopleRunErrorCode:
    if all(
        r.outcome is PeopleProviderOutcome.SKIPPED
        and r.skip_reason is PeopleSkipReason.COLLECTION_IN_PROGRESS
        for r in enabled
    ):
        return PeopleRunErrorCode.COLLECTION_IN_PROGRESS
    if all(r.persistence is PeoplePersistenceOutcome.PERSIST_FAILED for r in enabled):
        return PeopleRunErrorCode.PERSISTENCE_FAILED
    if all(r.failure_code is PeopleFailureCode.SUPPRESSION_UNAVAILABLE for r in enabled):
        return PeopleRunErrorCode.SUPPRESSION_UNAVAILABLE
    return PeopleRunErrorCode.COLLECTION_FAILED


def _failed(code: PeopleRunErrorCode) -> PeopleCollectionVerdict:
    return PeopleCollectionVerdict(PeopleCollectionStatus.FAILED, code)
