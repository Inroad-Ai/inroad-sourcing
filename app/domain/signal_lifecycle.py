"""Signal lifecycle (PR #7): how a stored signal is invalidated, and
reactivated, without deleting anything. Pure - the persistence layer
applies the transitions this module decides and writes one audit row per
transition. See docs/signals/DESIGN.md section 9.

Order safety, two rules (same principle as app/db/job_ingest.py's
observed_at ordering):
- an event observed at or before the last transition changes nothing, so a
  late or replayed observation can never flip a signal back;
- an automatic invalidation must also be newer than the last time the claim
  itself was seen - an older revision that lacks the claim cannot outvote a
  newer one that has it, whatever order they commit in.

Manual decisions: MANUAL_INVALIDATION sticks - no automatic event undoes or
replaces it - and only MANUAL_REACTIVATION (a person) reverses it."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum


class SignalLifecycleStatus(StrEnum):
    ACTIVE = "active"
    INVALIDATED = "invalidated"


class InvalidationReason(StrEnum):
    # The source changed and the claim is no longer in it (a correction or
    # an edit). A corrected claim reappears as a new signal, not this one.
    CLAIM_ABSENT_FROM_REVISION = "claim_absent_from_revision"
    # The exact URL returned 404/410 on enough spaced observations.
    SOURCE_REMOVED = "source_removed"
    # A person decided. Only a person may undo it.
    MANUAL_REVIEW = "manual_review"


class LifecycleEventKind(StrEnum):
    CLAIM_OBSERVED = "claim_observed"
    CLAIM_ABSENT_FROM_REVISION = "claim_absent_from_revision"
    SOURCE_REMOVAL_CONFIRMED = "source_removal_confirmed"
    MANUAL_INVALIDATION = "manual_invalidation"
    MANUAL_REACTIVATION = "manual_reactivation"


_AUTOMATIC_INVALIDATIONS = frozenset(
    {LifecycleEventKind.CLAIM_ABSENT_FROM_REVISION, LifecycleEventKind.SOURCE_REMOVAL_CONFIRMED}
)

_INVALIDATING: dict[LifecycleEventKind, InvalidationReason] = {
    LifecycleEventKind.CLAIM_ABSENT_FROM_REVISION: InvalidationReason.CLAIM_ABSENT_FROM_REVISION,
    LifecycleEventKind.SOURCE_REMOVAL_CONFIRMED: InvalidationReason.SOURCE_REMOVED,
    LifecycleEventKind.MANUAL_INVALIDATION: InvalidationReason.MANUAL_REVIEW,
}


@dataclass(frozen=True)
class LifecycleState:
    status: SignalLifecycleStatus
    reason: InvalidationReason | None
    changed_at: datetime  # observed_at of the event behind the last transition
    # Latest observation in which the claim was present (None: unknown).
    claim_last_observed_at: datetime | None = None

    def __post_init__(self) -> None:
        if (self.status is SignalLifecycleStatus.INVALIDATED) != (self.reason is not None):
            raise ValueError("an invalidated signal has a reason, an active one has none")
        for moment in (self.changed_at, self.claim_last_observed_at):
            if moment is not None and moment.tzinfo is None:
                raise ValueError("lifecycle times must be timezone-aware")


@dataclass(frozen=True)
class LifecycleEvent:
    kind: LifecycleEventKind
    observed_at: datetime

    def __post_init__(self) -> None:
        if self.observed_at.tzinfo is None:
            raise ValueError("observed_at must be timezone-aware")


@dataclass(frozen=True)
class LifecycleTransition:
    previous: LifecycleState
    current: LifecycleState
    event: LifecycleEvent


def apply_lifecycle_event(
    state: LifecycleState, event: LifecycleEvent
) -> LifecycleTransition | None:
    """The transition `event` causes, or None if it changes nothing."""
    if event.observed_at <= state.changed_at:
        return None
    if (
        event.kind in _AUTOMATIC_INVALIDATIONS
        and state.claim_last_observed_at is not None
        and event.observed_at <= state.claim_last_observed_at
    ):
        return None

    if event.kind is LifecycleEventKind.MANUAL_REACTIVATION:
        if state.status is SignalLifecycleStatus.ACTIVE:
            return None
        return _transition(state, event, SignalLifecycleStatus.ACTIVE, None)

    if event.kind is LifecycleEventKind.CLAIM_OBSERVED:
        if state.status is SignalLifecycleStatus.ACTIVE:
            return None
        if state.reason is InvalidationReason.MANUAL_REVIEW:
            return None
        return _transition(state, event, SignalLifecycleStatus.ACTIVE, None)

    reason = _INVALIDATING[event.kind]
    if state.status is SignalLifecycleStatus.INVALIDATED:
        # Already invalidated: only a manual decision replaces an automatic
        # reason, so a person's review is never masked by a later absence.
        if reason is InvalidationReason.MANUAL_REVIEW and state.reason is not reason:
            return _transition(state, event, SignalLifecycleStatus.INVALIDATED, reason)
        return None
    return _transition(state, event, SignalLifecycleStatus.INVALIDATED, reason)


def _transition(
    state: LifecycleState,
    event: LifecycleEvent,
    status: SignalLifecycleStatus,
    reason: InvalidationReason | None,
) -> LifecycleTransition:
    last_seen = state.claim_last_observed_at
    if event.kind is LifecycleEventKind.CLAIM_OBSERVED:
        last_seen = event.observed_at if last_seen is None else max(last_seen, event.observed_at)
    return LifecycleTransition(
        previous=state,
        current=LifecycleState(
            status=status,
            reason=reason,
            changed_at=event.observed_at,
            claim_last_observed_at=last_seen,
        ),
        event=event,
    )


@dataclass(frozen=True)
class SourceRemovalPolicy:
    """When "gone" responses add up to a removal. Mirrors job closure in
    PR #6: one bad response must never be enough."""

    required_gone_observations: int = 2
    min_spacing: timedelta = timedelta(hours=24)

    def __post_init__(self) -> None:
        if self.required_gone_observations < 2:
            raise ValueError("removal needs at least two observations")
        if self.min_spacing <= timedelta(0):
            raise ValueError("min_spacing must be positive")


DEFAULT_SOURCE_REMOVAL_POLICY = SourceRemovalPolicy()


def removal_confirmed(
    gone_observations: Sequence[datetime],
    *,
    last_present_at: datetime | None,
    policy: SourceRemovalPolicy = DEFAULT_SOURCE_REMOVAL_POLICY,
) -> bool:
    """`gone_observations` are the observed_at times of 404/410 responses
    for the exact URL - nothing else counts (see
    app.domain.signals.is_source_gone_status). Only observations after the
    item was last seen present count, and the earliest and latest of them
    must be at least `min_spacing` apart."""
    relevant = sorted(
        moment
        for moment in gone_observations
        if last_present_at is None or moment > last_present_at
    )
    if len(relevant) < policy.required_gone_observations:
        return False
    return relevant[-1] - relevant[0] >= policy.min_spacing
