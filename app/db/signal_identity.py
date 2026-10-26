"""Mentions and identity resolutions (DESIGN.md section 19). Both are
history: rows are only inserted, and a replay of the same mention or the
same decision adds nothing. Runs inside the caller's transaction and never
commits."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.signal_identity import (
    Mention,
    ProofKind,
    ProofStep,
    Resolution,
    ResolutionMethod,
    ResolutionStatus,
)
from app.models.signal_identity_resolution import SignalIdentityResolution
from app.models.signal_mention import SignalMention


@dataclass(frozen=True)
class StoredResolution:
    id: UUID
    mention_id: UUID
    resolution: Resolution


async def record_mention(
    db: AsyncSession, *, source_item_id: UUID, revision_id: UUID, mention: Mention
) -> UUID:
    """The mention's id; the existing row's when this revision already
    named it."""
    inserted = await db.scalar(
        insert(SignalMention)
        .values(
            source_item_id=source_item_id,
            revision_id=revision_id,
            kind=mention.kind.value,
            mention_key=mention.mention_key,
            name=mention.name,
            links=[asdict(link) for link in mention.links],
        )
        .on_conflict_do_nothing(constraint="signal_mentions_identity_key")
        .returning(SignalMention.id)
    )
    if inserted is not None:
        return inserted
    existing = await db.execute(
        select(SignalMention.id).where(
            SignalMention.revision_id == revision_id,
            SignalMention.kind == mention.kind.value,
            SignalMention.mention_key == mention.mention_key,
        )
    )
    return existing.scalar_one()


async def record_resolution(db: AsyncSession, *, mention_id: UUID, resolution: Resolution) -> UUID:
    """The decision's id. A decision for the same mention at the same
    instant is the same decision: the first one written stands."""
    inserted = await db.scalar(
        insert(SignalIdentityResolution)
        .values(
            mention_id=mention_id,
            status=resolution.status.value,
            method=resolution.method.value,
            domain=resolution.domain,
            proof=[{"kind": step.kind.value, "value": step.value} for step in resolution.proof],
            resolver_version=resolution.resolver_version,
            decided_at=resolution.decided_at,
        )
        .on_conflict_do_nothing(constraint="signal_identity_resolutions_mention_time_key")
        .returning(SignalIdentityResolution.id)
    )
    if inserted is not None:
        return inserted
    existing = await db.execute(
        select(SignalIdentityResolution.id).where(
            SignalIdentityResolution.mention_id == mention_id,
            SignalIdentityResolution.decided_at == resolution.decided_at,
        )
    )
    return existing.scalar_one()


async def current_resolution(db: AsyncSession, *, mention_id: UUID) -> StoredResolution | None:
    """The newest decision about a mention, or None if there is none yet."""
    row = (
        await db.execute(
            select(SignalIdentityResolution)
            .where(SignalIdentityResolution.mention_id == mention_id)
            .order_by(SignalIdentityResolution.decided_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    return StoredResolution(
        id=row.id,
        mention_id=row.mention_id,
        resolution=Resolution(
            status=ResolutionStatus(row.status),
            method=ResolutionMethod(row.method),
            decided_at=row.decided_at,
            resolver_version=row.resolver_version,
            domain=row.domain,
            proof=tuple(ProofStep(ProofKind(step["kind"]), step["value"]) for step in row.proof),
        ),
    )
