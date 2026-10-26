"""Signal currency (PR #7): whether a signal may be presented as current.
Computed at read time from explicit dates - never stored - so nothing goes
stale silently and no expiry job is needed. See docs/signals/DESIGN.md
section 10.

The rule is conservative by construction: a signal is current only when
its event date is known and certainly inside the type's window, it is
active, and its evidence was checked against content this service fetched.
Every unknown resolves to "not current", and the reasons are reported, so a
consumer can always tell *why*. Publication dates never become event
dates: without an event date, an old publication proves staleness (an
event is reported on or after it happens), while a recent one proves
nothing - `recency_unconfirmed`."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType

from app.domain.signal_lifecycle import SignalLifecycleStatus
from app.domain.signals import (
    EventDate,
    EventDateBasis,
    EvidenceCheck,
    PublishedAt,
    SignalType,
)


class Freshness(StrEnum):
    CURRENT = "current"
    STALE = "stale"
    # A month- or year-precision date that straddles the window boundary.
    WINDOW_BOUNDARY_UNCERTAIN = "window_boundary_uncertain"
    # No event date; published inside the window. The event may be old.
    RECENCY_UNCONFIRMED = "recency_unconfirmed"
    # Event dated after the item's publication: an announced plan whose
    # occurrence is not confirmed by this source.
    SCHEDULED = "scheduled"
    FUTURE_DATED = "future_dated"
    UNDATED = "undated"


class CurrencyBlocker(StrEnum):
    NOT_WITHIN_WINDOW = "not_within_window"  # freshness is anything but CURRENT
    INVALIDATED = "invalidated"
    EVIDENCE_NOT_CHECKED = "evidence_not_checked"  # provider metadata only


_DEFAULT_WINDOWS: dict[SignalType, timedelta] = {
    SignalType.FUNDING: timedelta(days=180),
    SignalType.ACQUISITION: timedelta(days=365),
    SignalType.LEADERSHIP_CHANGE: timedelta(days=180),
    SignalType.HIRING_ANNOUNCEMENT: timedelta(days=90),
    SignalType.EXPANSION: timedelta(days=180),
    SignalType.PARTNERSHIP: timedelta(days=180),
    SignalType.PRODUCT_LAUNCH: timedelta(days=90),
    SignalType.LAYOFF: timedelta(days=180),
}

# A window that replaces the type's for an event dated this way. A hiring
# post dated by its thread's month is current until the next month's thread
# closes (about 45 days from the month's first day); a company that posts
# again is current again.
_DEFAULT_BASIS_WINDOWS: dict[EventDateBasis, timedelta] = {
    EventDateBasis.THREAD_MONTH: timedelta(days=45),
}


@dataclass(frozen=True)
class FreshnessPolicy:
    windows: Mapping[SignalType, timedelta] = field(
        default_factory=lambda: MappingProxyType(dict(_DEFAULT_WINDOWS))
    )
    basis_windows: Mapping[EventDateBasis, timedelta] = field(
        default_factory=lambda: MappingProxyType(dict(_DEFAULT_BASIS_WINDOWS))
    )
    # Tolerance for clocks and time zones when comparing a date to "now" or
    # to a publication date.
    max_future_skew: timedelta = timedelta(days=1)
    # Provider-metadata-only signals (an index's headline, article never
    # fetched) are never current unless a reader explicitly allows it.
    allow_metadata_only_evidence: bool = False

    def __post_init__(self) -> None:
        missing = set(SignalType) - set(self.windows)
        if missing:
            raise ValueError(f"no window for: {sorted(t.value for t in missing)}")
        windows = (*self.windows.values(), *self.basis_windows.values())
        if any(window <= timedelta(0) for window in windows):
            raise ValueError("every window must be positive")
        if self.max_future_skew < timedelta(0):
            raise ValueError("max_future_skew must not be negative")

    def window_for(self, signal_type: SignalType, basis: EventDateBasis | None) -> timedelta:
        """The basis's window when it has one, else the type's."""
        if basis is not None and basis in self.basis_windows:
            return self.basis_windows[basis]
        return self.windows[signal_type]


DEFAULT_FRESHNESS_POLICY = FreshnessPolicy()


@dataclass(frozen=True)
class CurrencyInput:
    """What currency depends on - the same fields whether they come from a
    fresh candidate or a stored row."""

    signal_type: SignalType
    lifecycle_status: SignalLifecycleStatus
    evidence_check: EvidenceCheck
    event_date: EventDate | None = None
    published_at: PublishedAt | None = None


@dataclass(frozen=True)
class CurrencyAssessment:
    freshness: Freshness
    is_current: bool
    blockers: tuple[CurrencyBlocker, ...]
    window: timedelta
    # First day that counts as inside the window, for the reader's benefit.
    window_start: date


def assess_currency(
    signal: CurrencyInput,
    *,
    now: datetime,
    policy: FreshnessPolicy = DEFAULT_FRESHNESS_POLICY,
) -> CurrencyAssessment:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    now_utc = now.astimezone(UTC)
    basis = signal.event_date.basis if signal.event_date else None
    window = policy.window_for(signal.signal_type, basis)
    window_start = (now_utc - window).date()
    freshness = _freshness(signal, now_utc=now_utc, window_start=window_start, policy=policy)

    blockers: list[CurrencyBlocker] = []
    if freshness is not Freshness.CURRENT:
        blockers.append(CurrencyBlocker.NOT_WITHIN_WINDOW)
    if signal.lifecycle_status is not SignalLifecycleStatus.ACTIVE:
        blockers.append(CurrencyBlocker.INVALIDATED)
    if (
        signal.evidence_check is EvidenceCheck.PROVIDER_METADATA_ONLY
        and not policy.allow_metadata_only_evidence
    ):
        blockers.append(CurrencyBlocker.EVIDENCE_NOT_CHECKED)

    return CurrencyAssessment(
        freshness=freshness,
        is_current=not blockers,
        blockers=tuple(blockers),
        window=window,
        window_start=window_start,
    )


@dataclass(frozen=True)
class CurrencyBounds:
    """assess_currency's `is_current` rule as plain comparisons, for a reader
    that must filter in a query (keyset pagination of current signals only).
    A signal is current exactly when it is active; its evidence check is
    allowed; it has an event date with `window_start <= start <=
    latest_allowed`, where the window start is `basis_window_starts[basis]`
    when its basis has one and `window_starts[type]` otherwise; and it is
    not scheduled (its start is at most
    `future_skew_days` after a plausible publication date, i.e. one on or
    before `latest_allowed`). tests/test_company_signals_api.py holds the
    two in parity."""

    latest_allowed: date
    future_skew_days: int
    window_starts: Mapping[SignalType, date]
    basis_window_starts: Mapping[EventDateBasis, date]
    allow_metadata_only_evidence: bool


def currency_bounds(
    *, now: datetime, policy: FreshnessPolicy = DEFAULT_FRESHNESS_POLICY
) -> CurrencyBounds:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    now_utc = now.astimezone(UTC)
    return CurrencyBounds(
        latest_allowed=(now_utc + policy.max_future_skew).date(),
        # date + timedelta adds whole days only, as _freshness does.
        future_skew_days=policy.max_future_skew.days,
        window_starts=MappingProxyType(
            {kind: (now_utc - window).date() for kind, window in policy.windows.items()}
        ),
        basis_window_starts=MappingProxyType(
            {basis: (now_utc - window).date() for basis, window in policy.basis_windows.items()}
        ),
        allow_metadata_only_evidence=policy.allow_metadata_only_evidence,
    )


def _freshness(
    signal: CurrencyInput, *, now_utc: datetime, window_start: date, policy: FreshnessPolicy
) -> Freshness:
    latest_allowed = (now_utc + policy.max_future_skew).date()
    published = _plausible_published_date(signal.published_at, latest_allowed)

    event = signal.event_date
    if event is not None:
        if event.start > latest_allowed:
            return Freshness.FUTURE_DATED
        if published is not None and event.start > published + policy.max_future_skew:
            return Freshness.SCHEDULED
        if event.start >= window_start:
            # Even the earliest day the event could have happened is inside.
            return Freshness.CURRENT
        if event.end < window_start:
            return Freshness.STALE
        return Freshness.WINDOW_BOUNDARY_UNCERTAIN

    if published is None:
        return Freshness.UNDATED
    if published < window_start:
        return Freshness.STALE
    return Freshness.RECENCY_UNCONFIRMED


def _plausible_published_date(
    published_at: PublishedAt | None, latest_allowed: date
) -> date | None:
    """A publication date in the future is a data error, not a fact - it is
    ignored here rather than allowed to make something look recent."""
    if published_at is None:
        return None
    published = published_at.utc_date
    return published if published <= latest_allowed else None
