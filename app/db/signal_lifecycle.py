"""Persisting signal lifecycle transitions (PR #7). The rules are pure
(app/domain/signal_lifecycle.py); this module loads a signal's state under
its row lock, asks the domain what an event does, and writes the result
with exactly one audit row in signal_status_events. Nothing here deletes.

Used by app/db/signal_ingest.py for automatic events (claim observed,
claim absent from a revision, source removed) and directly for manual
review. A manual invalidation sticks: no automatic event reverses or
replaces it, only reactivate_signal (a person) does. None of these
functions commit."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import cast
from uuid import UUID

from sqlalchemy import Row, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.signal_lifecycle import (
    InvalidationReason,
    LifecycleEvent,
    LifecycleEventKind,
    LifecycleState,
    LifecycleTransition,
    SignalLifecycleStatus,
    apply_lifecycle_event,
)
from app.models.company_signal import CompanySignal
from app.models.signal_status_event import SignalStatusEvent


class Actor(StrEnum):
    SYSTEM = "system"
    MANUAL = "manual"


# The columns a lifecycle decision needs, in one place so every caller
# selects (and locks) the same shape.
LIFECYCLE_COLUMNS = (
    CompanySignal.id,
    CompanySignal.lifecycle_status,
    CompanySignal.invalidation_reason,
    CompanySignal.lifecycle_changed_at,
    CompanySignal.last_observed_at,
)


def state_of(row: Row) -> LifecycleState:
    return LifecycleState(
        status=SignalLifecycleStatus(row.lifecycle_status),
        reason=InvalidationReason(row.invalidation_reason) if row.invalidation_reason else None,
        changed_at=row.lifecycle_changed_at,
        claim_last_observed_at=row.last_observed_at,
    )


async def apply_event(
    db: AsyncSession,
    *,
    row: Row,
    event: LifecycleEvent,
    actor: Actor,
    run_id: UUID | None,
) -> LifecycleTransition | None:
    """`row` must have been read with LIFECYCLE_COLUMNS under a row lock in
    this transaction."""
    transition = apply_lifecycle_event(state_of(row), event)
    if transition is not None:
        await persist_transition(
            db, signal_id=row.id, transition=transition, actor=actor, run_id=run_id
        )
    return transition


async def persist_transition(
    db: AsyncSession,
    *,
    signal_id: UUID,
    transition: LifecycleTransition,
    actor: Actor,
    run_id: UUID | None,
) -> None:
    previous, current = transition.previous, transition.current
    result = cast(
        CursorResult,
        await db.execute(
            update(CompanySignal)
            .where(
                CompanySignal.id == signal_id,
                # Compare-and-set on the state the decision was made from;
                # with the row lock held this can only fail on a caller bug.
                CompanySignal.lifecycle_status == previous.status.value,
                CompanySignal.lifecycle_changed_at == previous.changed_at,
            )
            .values(
                lifecycle_status=current.status.value,
                invalidation_reason=current.reason.value if current.reason else None,
                lifecycle_changed_at=current.changed_at,
                updated_at=func.clock_timestamp(),
            )
        ),
    )
    if result.rowcount != 1:
        raise RuntimeError("signal lifecycle changed under its row lock")
    await record_event(
        db,
        signal_id=signal_id,
        kind=transition.event.kind,
        from_status=previous.status,
        to_status=current.status,
        reason=current.reason,
        observed_at=current.changed_at,
        actor=actor,
        run_id=run_id,
    )


async def record_event(
    db: AsyncSession,
    *,
    signal_id: UUID,
    kind: LifecycleEventKind,
    from_status: SignalLifecycleStatus | None,
    to_status: SignalLifecycleStatus,
    reason: InvalidationReason | None,
    observed_at: datetime,
    actor: Actor,
    run_id: UUID | None,
) -> None:
    db.add(
        SignalStatusEvent(
            signal_id=signal_id,
            event_kind=kind.value,
            from_status=from_status.value if from_status else None,
            to_status=to_status.value,
            reason=reason.value if reason else None,
            observed_at=observed_at,
            actor=actor.value,
            signal_run_id=run_id,
        )
    )
    await db.flush()


async def invalidate_signal(db: AsyncSession, *, signal_id: UUID) -> LifecycleTransition | None:
    """A person's decision that this signal is wrong. None if it already was."""
    return await _manual(db, signal_id, LifecycleEventKind.MANUAL_INVALIDATION)


async def reactivate_signal(db: AsyncSession, *, signal_id: UUID) -> LifecycleTransition | None:
    """A person's decision to undo any invalidation, including a manual one.
    None if the signal is already active."""
    return await _manual(db, signal_id, LifecycleEventKind.MANUAL_REACTIVATION)


async def _manual(
    db: AsyncSession, signal_id: UUID, kind: LifecycleEventKind
) -> LifecycleTransition | None:
    row = (
        await db.execute(
            select(*LIFECYCLE_COLUMNS, func.clock_timestamp().label("now"))
            .where(CompanySignal.id == signal_id)
            .with_for_update()
        )
    ).one_or_none()
    if row is None:
        raise LookupError("no such signal")
    # Batch observation times are clamped to the database clock, so "now"
    # is always after the last automatic transition.
    return await apply_event(
        db, row=row, event=LifecycleEvent(kind, row.now), actor=Actor.MANUAL, run_id=None
    )
