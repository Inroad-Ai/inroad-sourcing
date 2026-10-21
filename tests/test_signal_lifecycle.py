"""Lifecycle transitions and source-removal confirmation
(app/domain/signal_lifecycle.py): invalidation is a reasoned state change,
manual decisions stick, and late observations change nothing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.domain.signal_lifecycle import (
    InvalidationReason,
    LifecycleEvent,
    LifecycleEventKind,
    LifecycleState,
    SignalLifecycleStatus,
    SourceRemovalPolicy,
    apply_lifecycle_event,
    removal_confirmed,
)

T0 = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
LATER = T0 + timedelta(hours=1)

ACTIVE = LifecycleState(SignalLifecycleStatus.ACTIVE, None, T0)


def _invalidated(reason: InvalidationReason) -> LifecycleState:
    return LifecycleState(SignalLifecycleStatus.INVALIDATED, reason, T0)


def _event(kind: LifecycleEventKind, at: datetime = LATER) -> LifecycleEvent:
    return LifecycleEvent(kind, at)


def test_reobserving_an_active_claim_changes_nothing():
    assert apply_lifecycle_event(ACTIVE, _event(LifecycleEventKind.CLAIM_OBSERVED)) is None


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        (
            LifecycleEventKind.CLAIM_ABSENT_FROM_REVISION,
            InvalidationReason.CLAIM_ABSENT_FROM_REVISION,
        ),
        (LifecycleEventKind.SOURCE_REMOVAL_CONFIRMED, InvalidationReason.SOURCE_REMOVED),
        (LifecycleEventKind.MANUAL_INVALIDATION, InvalidationReason.MANUAL_REVIEW),
    ],
)
def test_active_signal_is_invalidated_with_a_reason(kind, reason):
    transition = apply_lifecycle_event(ACTIVE, _event(kind))
    assert transition is not None
    assert transition.previous == ACTIVE
    assert transition.current == LifecycleState(SignalLifecycleStatus.INVALIDATED, reason, LATER)


@pytest.mark.parametrize(
    "reason", [InvalidationReason.CLAIM_ABSENT_FROM_REVISION, InvalidationReason.SOURCE_REMOVED]
)
def test_automatic_invalidation_is_undone_when_the_claim_returns(reason):
    transition = apply_lifecycle_event(
        _invalidated(reason), _event(LifecycleEventKind.CLAIM_OBSERVED)
    )
    assert transition is not None
    assert transition.current == LifecycleState(
        SignalLifecycleStatus.ACTIVE, None, LATER, claim_last_observed_at=LATER
    )


def test_manual_invalidation_is_not_undone_by_a_reobservation():
    state = _invalidated(InvalidationReason.MANUAL_REVIEW)
    assert apply_lifecycle_event(state, _event(LifecycleEventKind.CLAIM_OBSERVED)) is None


def test_manual_review_replaces_an_automatic_reason():
    state = _invalidated(InvalidationReason.CLAIM_ABSENT_FROM_REVISION)
    transition = apply_lifecycle_event(state, _event(LifecycleEventKind.MANUAL_INVALIDATION))
    assert transition is not None
    assert transition.current.reason is InvalidationReason.MANUAL_REVIEW


@pytest.mark.parametrize(
    "kind",
    [LifecycleEventKind.CLAIM_ABSENT_FROM_REVISION, LifecycleEventKind.SOURCE_REMOVAL_CONFIRMED],
)
def test_automatic_events_never_mask_a_manual_review(kind):
    state = _invalidated(InvalidationReason.MANUAL_REVIEW)
    assert apply_lifecycle_event(state, _event(kind)) is None


def test_repeated_invalidation_is_a_no_op():
    state = _invalidated(InvalidationReason.CLAIM_ABSENT_FROM_REVISION)
    assert apply_lifecycle_event(state, _event(LifecycleEventKind.SOURCE_REMOVAL_CONFIRMED)) is None
    manual = _invalidated(InvalidationReason.MANUAL_REVIEW)
    assert apply_lifecycle_event(manual, _event(LifecycleEventKind.MANUAL_INVALIDATION)) is None


@pytest.mark.parametrize("at", [T0, T0 - timedelta(seconds=1)])
def test_late_or_replayed_events_change_nothing(at):
    """An observation at or before the last transition must not flip state,
    whichever order deliveries commit in."""
    invalidated = _invalidated(InvalidationReason.CLAIM_ABSENT_FROM_REVISION)
    assert apply_lifecycle_event(invalidated, _event(LifecycleEventKind.CLAIM_OBSERVED, at)) is None
    absent = _event(LifecycleEventKind.CLAIM_ABSENT_FROM_REVISION, at)
    assert apply_lifecycle_event(ACTIVE, absent) is None


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (SignalLifecycleStatus.INVALIDATED, None),
        (SignalLifecycleStatus.ACTIVE, InvalidationReason.SOURCE_REMOVED),
    ],
)
def test_state_reason_matches_status(status, reason):
    with pytest.raises(ValueError):
        LifecycleState(status, reason, T0)


def test_lifecycle_times_must_be_timezone_aware():
    with pytest.raises(ValueError):
        LifecycleState(SignalLifecycleStatus.ACTIVE, None, datetime(2026, 1, 1))
    with pytest.raises(ValueError):
        LifecycleEvent(LifecycleEventKind.CLAIM_OBSERVED, datetime(2026, 1, 1))


# --- source removal -----------------------------------------------------------------


def test_one_gone_response_is_never_a_removal():
    assert removal_confirmed([T0], last_present_at=None) is False


def test_two_gone_responses_too_close_together_are_not_a_removal():
    assert removal_confirmed([T0, T0 + timedelta(hours=23)], last_present_at=None) is False


def test_two_spaced_gone_responses_are_a_removal():
    assert removal_confirmed([T0, T0 + timedelta(hours=24)], last_present_at=None) is True


def test_gone_responses_before_the_item_was_last_seen_do_not_count():
    gone = [T0, T0 + timedelta(hours=30)]
    assert removal_confirmed(gone, last_present_at=T0 + timedelta(hours=1)) is False


def test_order_of_observations_does_not_matter():
    gone = [T0 + timedelta(hours=48), T0, T0 + timedelta(hours=5)]
    assert removal_confirmed(gone, last_present_at=None) is True


def test_stricter_policy_needs_more_observations():
    policy = SourceRemovalPolicy(required_gone_observations=3, min_spacing=timedelta(hours=1))
    two = [T0, T0 + timedelta(hours=2)]
    assert removal_confirmed(two, last_present_at=None, policy=policy) is False
    three = [*two, T0 + timedelta(hours=3)]
    assert removal_confirmed(three, last_present_at=None, policy=policy) is True


@pytest.mark.parametrize(("required", "spacing"), [(1, timedelta(hours=1)), (2, timedelta(0))])
def test_removal_policy_cannot_be_weakened_to_a_single_glitch(required, spacing):
    with pytest.raises(ValueError):
        SourceRemovalPolicy(required_gone_observations=required, min_spacing=spacing)


# --- manual reactivation and claim-recency ------------------------------------------


@pytest.mark.parametrize("reason", list(InvalidationReason))
def test_a_person_can_reactivate_any_invalidated_signal(reason):
    transition = apply_lifecycle_event(
        _invalidated(reason), _event(LifecycleEventKind.MANUAL_REACTIVATION)
    )
    assert transition is not None
    assert transition.current.status is SignalLifecycleStatus.ACTIVE
    assert transition.current.reason is None


def test_reactivating_an_active_signal_is_a_no_op():
    assert apply_lifecycle_event(ACTIVE, _event(LifecycleEventKind.MANUAL_REACTIVATION)) is None


@pytest.mark.parametrize(
    "kind",
    [LifecycleEventKind.CLAIM_ABSENT_FROM_REVISION, LifecycleEventKind.SOURCE_REMOVAL_CONFIRMED],
)
def test_an_older_absence_cannot_outvote_a_newer_sighting(kind):
    """Revision B (t=1h, claim missing) commits after revision C (t=2h, claim
    present): the absence is older than the last sighting and changes nothing."""
    seen_later = LifecycleState(
        SignalLifecycleStatus.ACTIVE, None, T0, claim_last_observed_at=T0 + timedelta(hours=2)
    )
    assert apply_lifecycle_event(seen_later, _event(kind, T0 + timedelta(hours=1))) is None
    assert apply_lifecycle_event(seen_later, _event(kind, T0 + timedelta(hours=3))) is not None


def test_manual_invalidation_is_not_blocked_by_a_recent_sighting():
    seen_later = LifecycleState(
        SignalLifecycleStatus.ACTIVE, None, T0, claim_last_observed_at=T0 + timedelta(hours=2)
    )
    event = _event(LifecycleEventKind.MANUAL_INVALIDATION, T0 + timedelta(hours=1))
    assert apply_lifecycle_event(seen_later, event) is not None


def test_transitions_carry_the_last_sighting_forward():
    state = LifecycleState(
        SignalLifecycleStatus.ACTIVE, None, T0, claim_last_observed_at=T0 + timedelta(hours=2)
    )
    invalidated = apply_lifecycle_event(
        state, _event(LifecycleEventKind.MANUAL_INVALIDATION, T0 + timedelta(hours=5))
    )
    assert invalidated is not None
    assert invalidated.current.claim_last_observed_at == T0 + timedelta(hours=2)
