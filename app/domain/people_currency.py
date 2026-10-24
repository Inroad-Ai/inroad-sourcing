"""Read-time currency for people observations (PR #8). Pure. See
docs/people/DESIGN.md section 7A.

Never stored, so nothing goes stale silently and no expiry job is needed.
The default is "not current" whenever anything is unknown, and every
reason is reported as a blocker. The read contract says "observed", never
"is": a team page can be months out of date on the day we read it.

Currency windows are never longer than retention: a row that retention
would purge can never read as current. CurrencyPolicy refuses a policy
that breaks that."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from app.domain.people import ChannelSubject, Currency, ListingStatus, PeopleInvariantError
from app.domain.people_retention import DEFAULT_RETENTION_POLICY, RetentionPolicy

# A worker clock slightly ahead of the reader's is not a "future" row.
CLOCK_SKEW = timedelta(minutes=5)


class CurrencyBlocker(StrEnum):
    NOT_LISTED = "not_listed"
    LISTING_UNKNOWN = "listing_unknown"
    OUTSIDE_WINDOW = "outside_window"
    SUPERSEDED = "superseded"
    AFFILIATION_NOT_CURRENT = "affiliation_not_current"
    FUTURE_OBSERVATION = "future_observation"


@dataclass(frozen=True)
class CurrencyPolicy:
    affiliation_window: timedelta = timedelta(days=90)
    role_window: timedelta = timedelta(days=90)
    channel_window: timedelta = timedelta(days=60)
    retention: RetentionPolicy = DEFAULT_RETENTION_POLICY

    def __post_init__(self) -> None:
        for name in ("affiliation_window", "role_window", "channel_window"):
            window = getattr(self, name)
            if window <= timedelta(0):
                raise ValueError(f"{name} must be positive")
            if window > self.retention.observation_retention:
                raise ValueError(f"{name} must not exceed observation retention")


DEFAULT_CURRENCY_POLICY = CurrencyPolicy()


@dataclass(frozen=True)
class CurrencyAssessment:
    currency: Currency
    blockers: tuple[CurrencyBlocker, ...] = ()
    # Two roles of one affiliation share the latest observation time.
    title_conflict: bool = False

    @property
    def is_current(self) -> bool:
        return self.currency is Currency.CURRENT


def _check_aware(*values: datetime) -> None:
    for value in values:
        if value.tzinfo is None or value.utcoffset() is None:
            raise PeopleInvariantError("currency times must be timezone-aware")


def _window(last_observed_at: datetime, now: datetime, window: timedelta) -> list[CurrencyBlocker]:
    _check_aware(last_observed_at, now)
    if last_observed_at > now + CLOCK_SKEW:
        return [CurrencyBlocker.FUTURE_OBSERVATION]
    if now - last_observed_at > window:
        return [CurrencyBlocker.OUTSIDE_WINDOW]
    return []


def _listing_blockers(listing: ListingStatus) -> list[CurrencyBlocker]:
    if listing is ListingStatus.NO_LONGER_LISTED:
        return [CurrencyBlocker.NOT_LISTED]
    if listing is ListingStatus.UNKNOWN:
        return [CurrencyBlocker.LISTING_UNKNOWN]
    return []


def _result(blockers: list[CurrencyBlocker], *, title_conflict: bool = False) -> CurrencyAssessment:
    if not blockers:
        return CurrencyAssessment(Currency.CURRENT, title_conflict=title_conflict)
    if CurrencyBlocker.NOT_LISTED in blockers:
        currency = Currency.NO_LONGER_LISTED
    elif CurrencyBlocker.SUPERSEDED in blockers:
        currency = Currency.SUPERSEDED
    else:
        currency = Currency.STALE
    return CurrencyAssessment(currency, tuple(blockers), title_conflict)


def assess_affiliation(
    *,
    listing: ListingStatus,
    last_observed_at: datetime,
    now: datetime,
    policy: CurrencyPolicy = DEFAULT_CURRENCY_POLICY,
) -> CurrencyAssessment:
    return _result(
        _listing_blockers(listing) + _window(last_observed_at, now, policy.affiliation_window)
    )


@dataclass(frozen=True)
class RoleDates:
    title_key: str
    last_observed_at: datetime


def assess_roles(
    *,
    affiliation: CurrencyAssessment,
    roles: Sequence[RoleDates],
    now: datetime,
    policy: CurrencyPolicy = DEFAULT_CURRENCY_POLICY,
) -> dict[str, CurrencyAssessment]:
    """A role is current only if its affiliation is, it is inside the
    window, and it is the most recently observed role of that affiliation.
    Exact ties keep every tied role and flag the conflict."""
    if not roles:
        return {}
    latest = max(role.last_observed_at for role in roles)
    tied = sum(1 for role in roles if role.last_observed_at == latest) > 1
    results: dict[str, CurrencyAssessment] = {}
    for role in roles:
        blockers = _window(role.last_observed_at, now, policy.role_window)
        if role.last_observed_at < latest:
            blockers.append(CurrencyBlocker.SUPERSEDED)
        if not affiliation.is_current:
            blockers.append(CurrencyBlocker.AFFILIATION_NOT_CURRENT)
        results[role.title_key] = _result(
            blockers, title_conflict=tied and role.last_observed_at == latest
        )
    return results


def assess_channel(
    *,
    subject: ChannelSubject,
    last_observed_at: datetime,
    now: datetime,
    listing: ListingStatus | None = None,
    policy: CurrencyPolicy = DEFAULT_CURRENCY_POLICY,
) -> CurrencyAssessment:
    blockers = _window(last_observed_at, now, policy.channel_window)
    if subject is ChannelSubject.PERSON:
        if listing is None:
            raise PeopleInvariantError("a person channel is assessed with the person's listing")
        blockers = _listing_blockers(listing) + blockers
    return _result(blockers)
