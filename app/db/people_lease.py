"""Collection leases and fencing for (domain, provider) - PR #8. The PR #7
model (app/db/signal_lease.py), kept parallel (D7). None of these functions
commit.

Acquiring increments `lease_epoch`, the fencing token; every batch locks the
state row and proves its lease (lock_fenced_state) before writing, so a
takeover, an expired lease or a redelivered older incarnation of the same
run can never write. All times are the database clock."""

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
from app.domain.people import PeopleProvider
from app.models.people_collection_state import PeopleCollectionState as State
from app.models.people_run import PeopleRun


class PeopleLeaseLostReason(StrEnum):
    MISSING = "missing"
    SUPERSEDED = "superseded"
    EXPIRED = "expired"


class PeopleLeaseLostError(Exception):
    def __init__(self, reason: PeopleLeaseLostReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True)
class PeopleLease:
    domain: str
    provider: PeopleProvider
    run_id: UUID
    epoch: int
    expires_at: datetime


@dataclass(frozen=True)
class PeopleLeaseAcquisition:
    lease: PeopleLease | None
    holder_run_id: UUID | None
    last_complete_at: datetime | None
    last_usable_at: datetime | None


async def acquire_lease(
    db: AsyncSession,
    *,
    domain: str,
    provider: PeopleProvider,
    run_id: UUID,
    duration: timedelta,
    run_attempt: int | None = None,
) -> PeopleLeaseAcquisition:
    """With `run_attempt`, only the incarnation holding the run's live claim
    may acquire, so a stale incarnation of the same run cannot fence out the
    current one."""
    claim_held = (
        exists().where(
            PeopleRun.id == run_id,
            PeopleRun.attempt == run_attempt,
            PeopleRun.status == "running",
            PeopleRun.claim_expires_at > func.clock_timestamp(),
        )
        if run_attempt is not None
        else None
    )
    await db.execute(
        insert(State).values(domain=domain, provider=provider.value).on_conflict_do_nothing()
    )
    now = func.clock_timestamp()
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
        return PeopleLeaseAcquisition(
            lease=PeopleLease(domain, provider, run_id, row.lease_epoch, row.lease_expires_at),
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
    return PeopleLeaseAcquisition(
        lease=None,
        holder_run_id=held.lease_run_id,
        last_complete_at=held.last_complete_at,
        last_usable_at=held.last_usable_at,
    )


async def renew_lease(db: AsyncSession, *, lease: PeopleLease, duration: timedelta) -> PeopleLease:
    now = func.clock_timestamp()
    expires_at = await db.scalar(
        update(State)
        .where(*_key(lease.domain, lease.provider), *_held(lease))
        .values(lease_expires_at=now + positive_interval(duration), updated_at=now)
        .returning(State.lease_expires_at)
    )
    if expires_at is None:
        raise PeopleLeaseLostError(await _why_lost(db, lease))
    return PeopleLease(lease.domain, lease.provider, lease.run_id, lease.epoch, expires_at)


async def release_lease(db: AsyncSession, *, lease: PeopleLease) -> bool:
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


async def lock_fenced_state(db: AsyncSession, lease: PeopleLease) -> datetime:
    """Lock the (domain, provider) row for the rest of the transaction and
    prove the lease is this holder's and live. Returns the database clock.
    Raises PeopleLeaseLostError before anything is written."""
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
        raise PeopleLeaseLostError(PeopleLeaseLostReason.MISSING)
    if row.lease_run_id != lease.run_id or row.lease_epoch != lease.epoch:
        raise PeopleLeaseLostError(PeopleLeaseLostReason.SUPERSEDED)
    if not row.live:
        raise PeopleLeaseLostError(PeopleLeaseLostReason.EXPIRED)
    now: datetime = row.now
    return now


async def _why_lost(db: AsyncSession, lease: PeopleLease) -> PeopleLeaseLostReason:
    row = (
        await db.execute(
            select(State.lease_run_id, State.lease_epoch).where(*_key(lease.domain, lease.provider))
        )
    ).one_or_none()
    if row is None:
        return PeopleLeaseLostReason.MISSING
    if row.lease_run_id != lease.run_id or row.lease_epoch != lease.epoch:
        return PeopleLeaseLostReason.SUPERSEDED
    return PeopleLeaseLostReason.EXPIRED


def _key(domain: str, provider: PeopleProvider) -> tuple[Any, ...]:
    return (State.domain == domain, State.provider == provider.value)


def _held(lease: PeopleLease) -> tuple[Any, ...]:
    return (
        State.lease_run_id == lease.run_id,
        State.lease_epoch == lease.epoch,
        State.lease_expires_at > func.clock_timestamp(),
    )
