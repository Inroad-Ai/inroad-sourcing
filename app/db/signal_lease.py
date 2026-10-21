"""Collection leases and fencing for (domain, provider) - PR #7. None of
these functions commit; acquire/renew/release should be committed at once.

A lease says "run R may collect provider P for domain D until T". Taking
it increments `lease_epoch`, the fencing token, and every write a holder
makes is checked against that token under the state row's lock
(lock_fenced_state). That is what makes expiry safe, not just the expiry
itself:

- A takeover needs the same row lock, so it is serialized with any batch
  in flight. Either the batch commits first - it verified a live lease of
  its own epoch, and its writes are linearized before the takeover - or the
  takeover commits first, bumping the epoch, and the batch is refused.
- After a takeover the old holder's epoch no longer matches, so nothing it
  sends later is written, however long it was paused.
- A holder whose lease merely expired (no takeover yet) is refused too:
  holders renew; an expired lease is lost, never silently resumed.
- Re-acquiring as the same run (a redelivered job) also bumps the epoch, so
  an older incarnation of that very run is fenced out as well.

All times are the database clock (clock_timestamp()), never a worker's."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, cast
from uuid import UUID

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.transaction_limits import positive_interval
from app.domain.signals import SignalProvider
from app.models.signal_collection_state import SignalCollectionState as State
from app.models.signal_run import SignalRun


class LeaseLostReason(StrEnum):
    MISSING = "missing"
    SUPERSEDED = "superseded"  # another acquisition bumped the epoch
    EXPIRED = "expired"


class LeaseLostError(Exception):
    """The caller no longer holds the lease; nothing it writes may land."""

    def __init__(self, reason: LeaseLostReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True)
class Lease:
    domain: str
    provider: SignalProvider
    run_id: UUID
    epoch: int
    expires_at: datetime


@dataclass(frozen=True)
class LeaseAcquisition:
    """`lease` is None when another run holds a live lease (the provider is
    then skipped as collection_in_progress). The last-attempt fields let the
    caller decide recently_collected without a second query."""

    lease: Lease | None
    holder_run_id: UUID | None
    last_complete_at: datetime | None
    last_usable_at: datetime | None


async def acquire_lease(
    db: AsyncSession,
    *,
    domain: str,
    provider: SignalProvider,
    run_id: UUID,
    duration: timedelta,
    run_attempt: int | None = None,
) -> LeaseAcquisition:
    """`run_attempt`, when given, fences the acquisition on the run claim
    too: only the incarnation that holds the run's live claim (that
    attempt, running, unexpired) may acquire. Otherwise a stale incarnation
    of the same run - whose claim was taken over - could re-acquire as the
    same run id and fence out the current one."""
    claim_held = (
        exists().where(
            SignalRun.id == run_id,
            SignalRun.attempt == run_attempt,
            SignalRun.status == "running",
            SignalRun.claim_expires_at > func.clock_timestamp(),
        )
        if run_attempt is not None
        else None
    )
    await db.execute(
        insert(State).values(domain=domain, provider=provider.value).on_conflict_do_nothing()
    )
    now = func.clock_timestamp()
    # Under READ COMMITTED a concurrent acquirer waits for this row's lock and
    # then re-evaluates the WHERE against the committed winner - so exactly
    # one of several simultaneous acquisitions succeeds.
    row = (
        await db.execute(
            update(State)
            .where(
                *_key(domain, provider),
                or_(
                    State.lease_expires_at.is_(None),
                    State.lease_expires_at <= now,
                    State.lease_run_id == run_id,
                ),
                *([claim_held] if claim_held is not None else []),
            )
            .values(
                lease_run_id=run_id,
                lease_epoch=State.lease_epoch + 1,
                lease_expires_at=now + positive_interval(duration),
                updated_at=now,
            )
            .returning(
                State.lease_epoch,
                State.lease_expires_at,
                State.last_complete_at,
                State.last_usable_at,
            )
        )
    ).one_or_none()
    if row is not None:
        return LeaseAcquisition(
            lease=Lease(domain, provider, run_id, row.lease_epoch, row.lease_expires_at),
            holder_run_id=run_id,
            last_complete_at=row.last_complete_at,
            last_usable_at=row.last_usable_at,
        )
    held = (
        await db.execute(
            select(State.lease_run_id, State.last_complete_at, State.last_usable_at).where(
                *_key(domain, provider)
            )
        )
    ).one()
    return LeaseAcquisition(
        lease=None,
        holder_run_id=held.lease_run_id,
        last_complete_at=held.last_complete_at,
        last_usable_at=held.last_usable_at,
    )


async def renew_lease(db: AsyncSession, *, lease: Lease, duration: timedelta) -> Lease:
    now = func.clock_timestamp()
    expires_at = await db.scalar(
        update(State)
        .where(*_key(lease.domain, lease.provider), *_held(lease))
        .values(lease_expires_at=now + positive_interval(duration), updated_at=now)
        .returning(State.lease_expires_at)
    )
    if expires_at is None:
        raise LeaseLostError(await _why_lost(db, lease))
    return Lease(lease.domain, lease.provider, lease.run_id, lease.epoch, expires_at)


async def release_lease(db: AsyncSession, *, lease: Lease) -> bool:
    """End the lease now. A no-op (False) if it was already superseded. The
    run id stays on the row for audit."""
    result = cast(
        CursorResult,
        await db.execute(
            update(State)
            .where(
                *_key(lease.domain, lease.provider),
                State.lease_run_id == lease.run_id,
                State.lease_epoch == lease.epoch,
            )
            .values(lease_expires_at=func.clock_timestamp(), updated_at=func.clock_timestamp())
        ),
    )
    return result.rowcount == 1


async def lock_fenced_state(db: AsyncSession, lease: Lease) -> datetime:
    """Take the (domain, provider) row lock for the rest of the transaction
    and prove the lease is still this holder's and live. Returns the
    database clock at the check. Raises LeaseLostError otherwise - before
    anything has been written."""
    row = (
        await db.execute(
            select(
                State.lease_run_id,
                State.lease_epoch,
                (State.lease_expires_at > func.clock_timestamp()).label("live"),
                func.clock_timestamp().label("now"),
            )
            .where(*_key(lease.domain, lease.provider))
            .with_for_update()
        )
    ).one_or_none()
    if row is None:
        raise LeaseLostError(LeaseLostReason.MISSING)
    if row.lease_run_id != lease.run_id or row.lease_epoch != lease.epoch:
        raise LeaseLostError(LeaseLostReason.SUPERSEDED)
    if not row.live:
        raise LeaseLostError(LeaseLostReason.EXPIRED)
    now: datetime = row.now
    return now


async def _why_lost(db: AsyncSession, lease: Lease) -> LeaseLostReason:
    row = (
        await db.execute(
            select(State.lease_run_id, State.lease_epoch).where(*_key(lease.domain, lease.provider))
        )
    ).one_or_none()
    if row is None:
        return LeaseLostReason.MISSING
    if row.lease_run_id != lease.run_id or row.lease_epoch != lease.epoch:
        return LeaseLostReason.SUPERSEDED
    return LeaseLostReason.EXPIRED


def _key(domain: str, provider: SignalProvider) -> tuple[Any, ...]:
    return (State.domain == domain, State.provider == provider.value)


def _held(lease: Lease) -> tuple[Any, ...]:
    return (
        State.lease_run_id == lease.run_id,
        State.lease_epoch == lease.epoch,
        State.lease_expires_at > func.clock_timestamp(),
    )
