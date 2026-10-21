"""What one provider hands to persistence for one company (PR #7 Stage 2).
Pure. app/db/signal_ingest.py applies a SignalBatch in one transaction,
fenced by the provider's lease; see docs/signals/DESIGN.md section 11.

A batch is everything one provider attempt observed: the source items it
read (each with the claims classified from it), and the exact URLs it found
gone (404/410). Its invariants are checked here so the database layer can
trust its input shape and enforce only what needs the database: identity,
order, fencing and history."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from app.domain.signal_outcomes import ProviderOutcome, ProviderStats
from app.domain.signals import (
    MAX_URL_CHARS,
    SIGNAL_CLASSIFIER_VERSION,
    SignalCandidate,
    SignalFailureCode,
    SignalProvider,
    SourceItem,
    is_source_gone_status,
    source_key_for_url,
)

# Outcomes that are recorded as a provider attempt. DISABLED and SKIPPED
# providers never ran, so they have nothing to record and hold no lease.
_RECORDED_OUTCOMES = frozenset(
    {
        ProviderOutcome.NO_SOURCES,
        ProviderOutcome.SUCCEEDED,
        ProviderOutcome.PARTIAL,
        ProviderOutcome.FAILED,
    }
)


class InvalidBatchError(ValueError):
    pass


@dataclass(frozen=True)
class ObservedItem:
    source: SourceItem
    candidates: tuple[SignalCandidate, ...] = ()
    # True only when the classifier ran over this whole revision for the
    # batch's domain, so a stored claim that is missing here is absent from
    # this revision. False (classification skipped, budget ran out, body not
    # read) never invalidates anything.
    classification_complete: bool = False

    def __post_init__(self) -> None:
        for candidate in self.candidates:
            if candidate.source != self.source:
                raise InvalidBatchError("a candidate must come from the item it is listed under")
        keys = [candidate.identity_key for candidate in self.candidates]
        if len(set(keys)) != len(keys):
            raise InvalidBatchError("duplicate claim in one item")


@dataclass(frozen=True)
class GoneObservation:
    """The exact URL of a known source item answered 404 or 410. Nothing
    else - not a timeout, a 5xx, a 429 or a robots denial - is one."""

    provider: SignalProvider
    normalized_url: str
    status_code: int
    observed_at: datetime

    def __post_init__(self) -> None:
        if not is_source_gone_status(self.status_code):
            raise InvalidBatchError("only 404 and 410 count as gone")
        if self.observed_at.tzinfo is None:
            raise InvalidBatchError("observed_at must be timezone-aware")

    @property
    def source_key(self) -> str:
        return source_key_for_url(self.normalized_url)


@dataclass(frozen=True)
class SignalBatch:
    domain: str
    provider: SignalProvider
    outcome: ProviderOutcome
    # When the provider attempt began: recorded on the attempt, never used to
    # order item observations (each item carries its own observed_at).
    started_at: datetime
    failure_code: SignalFailureCode | None = None
    stats: ProviderStats = field(default_factory=ProviderStats)
    items: tuple[ObservedItem, ...] = ()
    gone: tuple[GoneObservation, ...] = ()
    sources: tuple[SourceRegistration, ...] = ()
    # First-party only: the company identity this attempt observed.
    company_identity: CompanyIdentity | None = None
    classifier_version: str = SIGNAL_CLASSIFIER_VERSION

    def __post_init__(self) -> None:
        if self.outcome not in _RECORDED_OUTCOMES:
            raise InvalidBatchError(f"a {self.outcome.value} provider has nothing to persist")
        needs_code = self.outcome in (ProviderOutcome.FAILED, ProviderOutcome.PARTIAL)
        if needs_code != (self.failure_code is not None):
            raise InvalidBatchError("failed and partial batches need a failure code; others not")
        if self.outcome in (ProviderOutcome.FAILED, ProviderOutcome.NO_SOURCES) and (
            self.items or self.gone
        ):
            raise InvalidBatchError(f"a {self.outcome.value} batch carries no observations")
        if self.started_at.tzinfo is None:
            raise InvalidBatchError("started_at must be timezone-aware")

        item_keys: set[str] = set()
        for item in self.items:
            if item.source.provider is not self.provider:
                raise InvalidBatchError("item from another provider")
            if item.source.source_key in item_keys:
                raise InvalidBatchError("one observation per source item per batch")
            item_keys.add(item.source.source_key)
            for candidate in item.candidates:
                if candidate.domain != self.domain:
                    raise InvalidBatchError("candidate for another domain")
                if candidate.classifier_version != self.classifier_version:
                    raise InvalidBatchError("one classifier version per batch")
        gone_keys: set[str] = set()
        for gone in self.gone:
            if gone.provider is not self.provider:
                raise InvalidBatchError("gone observation from another provider")
            if gone.source_key in item_keys or gone.source_key in gone_keys:
                raise InvalidBatchError("a source is either present or gone, once, per batch")
            gone_keys.add(gone.source_key)
        if self.provider is not SignalProvider.FIRST_PARTY and (
            self.sources or self.company_identity
        ):
            raise InvalidBatchError("only the first-party provider has a registry and identity")
        source_keys = [source.source_key for source in self.sources]
        if len(set(source_keys)) != len(source_keys):
            raise InvalidBatchError("one registration per source per batch")

    @property
    def usable(self) -> bool:
        """Matches ProviderReport.usable for a persisted batch."""
        return self.outcome is not ProviderOutcome.FAILED


@dataclass(frozen=True)
class CompanyIdentity:
    """What the first-party provider learned about who the company is: the
    site its domain resolves to now, and the names that site gives itself
    (og:site_name, Organization JSON-LD). Third-party providers (GDELT)
    query by these names and nothing else - never a guessed name."""

    site: str
    names: tuple[str, ...]
    observed_at: datetime

    def __post_init__(self) -> None:
        if not self.site or self.observed_at.tzinfo is None:
            raise InvalidBatchError("an identity needs a site and an aware time")
        if len(self.names) > 10 or any(not name or len(name) > 100 for name in self.names):
            raise InvalidBatchError("at most 10 names of at most 100 characters")


class SourceRegistryKind(StrEnum):
    FEED = "feed"
    INDEX_PAGE = "index_page"  # a news/press/blog listing page


class SourceFoundVia(StrEnum):
    REGISTRY = "registry"  # known from an earlier signal run
    STORED_DISCOVERY = "stored_discovery"  # a recent research run's discovery
    OWN_DISCOVERY = "own_discovery"  # the reduced discovery fallback
    FEED_AUTODISCOVERY = "feed_autodiscovery"  # <link rel="alternate"> on a page


@dataclass(frozen=True)
class SourceRegistration:
    """A first-party news source (feed or listing page) a provider attempt
    found or used, and how fetching it went (`fetch_outcome` None = read
    fine, absent = not fetched this time). Persisted with the batch, so the
    next run can skip discovery."""

    normalized_url: str
    kind: SourceRegistryKind
    site: str
    found_via: SourceFoundVia
    observed_at: datetime
    fetched: bool = False
    fetch_outcome: SignalFailureCode | None = None

    def __post_init__(self) -> None:
        if not self.normalized_url or len(self.normalized_url) > MAX_URL_CHARS:
            raise InvalidBatchError("a source needs a bounded URL")
        if self.observed_at.tzinfo is None:
            raise InvalidBatchError("observed_at must be timezone-aware")
        if self.fetch_outcome is not None and not self.fetched:
            raise InvalidBatchError("only a fetched source has a fetch outcome")

    @property
    def source_key(self) -> str:
        return source_key_for_url(self.normalized_url)


@dataclass(frozen=True)
class RegisteredSource:
    """A source read back from the registry for the next run."""

    normalized_url: str
    kind: SourceRegistryKind
    site: str
    consecutive_failures: int


class SignalApplyStatus(StrEnum):
    APPLIED = "applied"
    # This (run, provider, lease epoch) was already applied: a redelivery.
    ALREADY_APPLIED = "already_applied"


@dataclass(frozen=True)
class SignalApplyReport:
    status: SignalApplyStatus
    items_upserted: int = 0
    revisions_created: int = 0
    signals_created: int = 0
    signals_reobserved: int = 0
    evidence_added: int = 0
    signals_invalidated: int = 0
    signals_reactivated: int = 0
    absences_recorded: int = 0
    sources_removed: int = 0
    sources_registered: int = 0
