"""Run outcomes for company-signal collection (PR #7): what each provider
did, and what the run as a whole may claim. Pure. See
docs/signals/DESIGN.md section 12.

The rule this module exists for: a failed collection is never represented
as a successful empty result. A provider that could not look reports
`failed` with a code; one that looked and found nothing reports
`succeeded` or `no_sources` with the counts that prove it looked. A run
with nothing usable is `failed`, never "completed with zero signals"."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from app.domain.job_board import PersistErrorCode
from app.domain.signals import SignalFailureCode, SignalProvider


class ProviderOutcome(StrEnum):
    DISABLED = "disabled"  # flag off; nothing attempted
    SKIPPED = "skipped"  # enabled but not run - see SkipReason
    NO_SOURCES = "no_sources"  # looked; the company has no discoverable sources
    SUCCEEDED = "succeeded"  # every source found was read within limits
    PARTIAL = "partial"  # some read, some failed or a limit was hit
    FAILED = "failed"  # nothing usable read


class SkipReason(StrEnum):
    # A usable collection newer than min_recollect_interval exists.
    RECENTLY_COLLECTED = "recently_collected"
    # Another run holds the (domain, provider) lease.
    COLLECTION_IN_PROGRESS = "collection_in_progress"
    # A provider that needs the company's identity from the first-party site
    # (GDELT: names to query by) has none - first-party has never resolved
    # it. Not an empty result: nothing was looked at.
    IDENTITY_UNAVAILABLE = "identity_unavailable"


class PersistenceOutcome(StrEnum):
    NOT_ATTEMPTED = "not_attempted"
    PERSISTED = "persisted"
    PERSIST_FAILED = "persist_failed"


class SignalPersistErrorCode(StrEnum):
    """Why persisting a provider's batch failed. The database codes mirror
    app.domain.job_board.PersistErrorCode one-to-one (so
    app/db/persist_error.classify_persist_error is reused unchanged, see
    from_persist_error); LEASE_LOST is signal-specific: the batch's lease was
    superseded or expired, so its writes were refused (fencing)."""

    LOCK_TIMEOUT = "lock_timeout"
    STATEMENT_TIMEOUT = "statement_timeout"
    DEADLOCK = "deadlock"
    POOL_TIMEOUT = "pool_timeout"
    CONNECTION_ERROR = "connection_error"
    DATABASE_ERROR = "database_error"
    UNEXPECTED_ERROR = "unexpected_error"
    LEASE_LOST = "lease_lost"


def from_persist_error(code: PersistErrorCode) -> SignalPersistErrorCode:
    return SignalPersistErrorCode(code.value)


class CollectionStatus(StrEnum):
    OK = "ok"
    PARTIAL = "partial"
    FAILED = "failed"


class RunErrorCode(StrEnum):
    """Public, generic codes for a failed signal run (signal_runs.error_code)."""

    NO_PROVIDERS_ENABLED = "no_providers_enabled"
    COLLECTION_FAILED = "collection_failed"
    PERSISTENCE_FAILED = "persistence_failed"
    COLLECTION_IN_PROGRESS = "collection_in_progress"
    # Set by the run lifecycle (Stage 5), never derived from reports here.
    COLLECTION_DISABLED = "collection_disabled"
    DISPATCH_FAILED = "dispatch_failed"
    # Workers kept dying on this run: it was claimed the maximum number of
    # times without finishing, and the recovery sweep gave up on it.
    RUN_ABANDONED = "run_abandoned"
    UNEXPECTED_ERROR = "unexpected_error"


# The public, generic message stored next to each code on a failed run
# (signal_runs.error_message) - never exception text.
RUN_ERROR_MESSAGES: dict[RunErrorCode, str] = {
    RunErrorCode.NO_PROVIDERS_ENABLED: "No signal provider is enabled.",
    RunErrorCode.COLLECTION_FAILED: "Signal collection failed for every enabled provider.",
    RunErrorCode.PERSISTENCE_FAILED: "Collected signals could not be saved.",
    RunErrorCode.COLLECTION_IN_PROGRESS: "Another run is already collecting for this company.",
    RunErrorCode.COLLECTION_DISABLED: "Signal collection is disabled.",
    RunErrorCode.DISPATCH_FAILED: "The signal job could not be queued.",
    RunErrorCode.RUN_ABANDONED: "The signal job did not finish after repeated attempts.",
    RunErrorCode.UNEXPECTED_ERROR: "The signal job failed unexpectedly.",
}


@dataclass
class ProviderStats:
    requests_made: int = 0
    sources_found: int = 0
    sources_read: int = 0
    items_seen: int = 0
    items_out_of_window: int = 0
    items_skipped_by_directive: int = 0  # meta robots noindex/noarchive/nosnippet
    items_blocked_by_robots: int = 0  # robots.txt disallows the item's URL
    items_out_of_scope: int = 0  # a link off the company's own site - never fetched
    items_identity_not_established: int = 0  # publisher-only or mention-only
    items_unclassified: int = 0
    items_invalid: int = 0  # a candidate broke a contract invariant
    candidates: int = 0
    signals_created: int = 0
    signals_reobserved: int = 0
    signals_invalidated: int = 0
    limits_hit: list[SignalFailureCode] = field(default_factory=list)

    def __post_init__(self) -> None:
        for name, value in vars(self).items():
            if isinstance(value, int) and value < 0:
                raise ValueError(f"{name} must not be negative")


@dataclass(frozen=True)
class ProviderReport:
    provider: SignalProvider
    outcome: ProviderOutcome
    persistence: PersistenceOutcome = PersistenceOutcome.NOT_ATTEMPTED
    failure_code: SignalFailureCode | None = None
    skip_reason: SkipReason | None = None
    persist_error: SignalPersistErrorCode | None = None
    stats: ProviderStats = field(default_factory=ProviderStats)

    def __post_init__(self) -> None:
        outcome = self.outcome
        not_run = outcome in (ProviderOutcome.DISABLED, ProviderOutcome.SKIPPED)
        if (outcome is ProviderOutcome.SKIPPED) != (self.skip_reason is not None):
            raise ValueError("a skip reason is required for, and only for, a skipped provider")
        needs_code = outcome in (ProviderOutcome.FAILED, ProviderOutcome.PARTIAL)
        if needs_code != (self.failure_code is not None):
            raise ValueError("failed and partial outcomes need a failure code; others must not")
        if not_run and (
            self.stats.requests_made or self.persistence is not PersistenceOutcome.NOT_ATTEMPTED
        ):
            raise ValueError("a provider that did not run made no requests and persisted nothing")
        if outcome is ProviderOutcome.FAILED and self.persistence is PersistenceOutcome.PERSISTED:
            raise ValueError("a failed collection has nothing usable to persist")
        if outcome is ProviderOutcome.NO_SOURCES and self.stats.sources_found:
            raise ValueError("no_sources means zero sources were found")
        if (self.persistence is PersistenceOutcome.PERSIST_FAILED) != (
            self.persist_error is not None
        ):
            raise ValueError("a persist error goes with, and only with, persist_failed")

    @property
    def usable(self) -> bool:
        """This run (or, for recently_collected, a recent one) produced data
        a reader can rely on for this provider."""
        if self.outcome is ProviderOutcome.SKIPPED:
            return self.skip_reason is SkipReason.RECENTLY_COLLECTED
        if self.outcome in (
            ProviderOutcome.SUCCEEDED,
            ProviderOutcome.NO_SOURCES,
            ProviderOutcome.PARTIAL,
        ):
            return self.persistence is not PersistenceOutcome.PERSIST_FAILED
        return False


@dataclass(frozen=True)
class CollectionVerdict:
    status: CollectionStatus
    # Set only with FAILED - the run's public error code.
    run_error_code: RunErrorCode | None = None


def derive_collection_verdict(reports: Sequence[ProviderReport]) -> CollectionVerdict:
    providers = [report.provider for report in reports]
    if len(set(providers)) != len(providers):
        raise ValueError("one report per provider")

    enabled = [report for report in reports if report.outcome is not ProviderOutcome.DISABLED]
    if not enabled:
        return _failed(RunErrorCode.NO_PROVIDERS_ENABLED)

    usable = [report for report in enabled if report.usable]
    if not usable:
        return _failed(_failure_code(enabled))
    if len(usable) == len(enabled) and all(
        report.outcome is not ProviderOutcome.PARTIAL for report in usable
    ):
        return CollectionVerdict(status=CollectionStatus.OK)
    return CollectionVerdict(status=CollectionStatus.PARTIAL)


def _failure_code(enabled: Sequence[ProviderReport]) -> RunErrorCode:
    if all(
        report.outcome is ProviderOutcome.SKIPPED
        and report.skip_reason is SkipReason.COLLECTION_IN_PROGRESS
        for report in enabled
    ):
        return RunErrorCode.COLLECTION_IN_PROGRESS
    if all(report.persistence is PersistenceOutcome.PERSIST_FAILED for report in enabled):
        return RunErrorCode.PERSISTENCE_FAILED
    return RunErrorCode.COLLECTION_FAILED


def _failed(code: RunErrorCode) -> CollectionVerdict:
    return CollectionVerdict(status=CollectionStatus.FAILED, run_error_code=code)
