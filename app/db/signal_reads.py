"""Read queries for GET /v1/company-signals (PR #7 Stage 5). Read-only.

Signals come back newest-discovered first, by keyset - (first_observed_at,
id) descending, served by company_signals_domain_read_idx - so pages stay
stable while new signals arrive and no OFFSET scan grows with depth. Each
signal is joined to its source item and its *current* revision (the head
revision, whose dates and evidence the response shows), and evidence is
loaded for exactly that revision, so a response never mixes a revision's
dates with another revision's excerpts.

`current` restricts the listing to signals that are current at read time,
in SQL (CurrencyBounds), so the keyset pages over current signals only and
a page is short only at the end of the list."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Date, and_, case, cast, func, not_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.signal_freshness import CurrencyBounds
from app.domain.signal_lifecycle import SignalLifecycleStatus
from app.domain.signals import MAX_EXCERPTS_PER_SIGNAL, EvidenceCheck
from app.models.company_signal import CompanySignal as Signal
from app.models.signal_collection_state import SignalCollectionState as State
from app.models.signal_evidence import SignalEvidence as Evidence
from app.models.signal_source_item import SignalSourceItem as Item
from app.models.signal_source_revision import SignalSourceRevision as Revision

_SIGNAL_COLUMNS = (
    Signal.id,
    Signal.signal_type,
    Signal.claim_role,
    Signal.claim_subject,
    Signal.title,
    Signal.description,
    Signal.counterparty,
    Signal.publisher_relation,
    Signal.participant_basis,
    Signal.matched_alias,
    Signal.claim_source,
    Signal.evidence_check,
    Signal.independent_verification,
    Signal.event_date,
    Signal.event_date_precision,
    Signal.event_date_basis,
    Signal.event_date_evidence,
    Signal.classifier_version,
    Signal.lifecycle_status,
    Signal.invalidation_reason,
    Signal.lifecycle_changed_at,
    Signal.first_observed_at,
    Signal.last_observed_at,
    Signal.current_revision_id,
    Item.provider,
    Item.normalized_url,
    Item.publisher_host,
    Revision.kind.label("source_kind"),
    Revision.published_at,
    Revision.published_at_source,
    Revision.provider_seen_at,
)


async def list_signals(
    db: AsyncSession,
    *,
    domain: str,
    include_invalidated: bool,
    after: tuple[datetime, UUID] | None,
    limit: int,
    current: CurrencyBounds | None = None,
) -> list[Any]:
    """Up to `limit + 1` rows, so the caller can tell whether a next page exists."""
    query = (
        select(*_SIGNAL_COLUMNS)
        .join(Item, Item.id == Signal.source_item_id)
        .join(Revision, Revision.id == Signal.current_revision_id)
        .where(Signal.domain == domain)
    )
    if not include_invalidated:
        query = query.where(Signal.lifecycle_status == SignalLifecycleStatus.ACTIVE.value)
    if current is not None:
        query = query.where(*_is_current(current))
    if after is not None:
        query = query.where(tuple_(Signal.first_observed_at, Signal.id) < tuple_(*after))
    query = query.order_by(Signal.first_observed_at.desc(), Signal.id.desc()).limit(limit + 1)
    return list((await db.execute(query)).all())


async def list_feed(
    db: AsyncSession, *, after: tuple[datetime, UUID] | None, limit: int
) -> list[Any]:
    """Active signals across every domain, oldest written first by
    (created_at, id), served by company_signals_feed_idx."""
    query = (
        select(*_SIGNAL_COLUMNS, Signal.domain, Signal.created_at)
        .join(Item, Item.id == Signal.source_item_id)
        .join(Revision, Revision.id == Signal.current_revision_id)
        .where(Signal.lifecycle_status == SignalLifecycleStatus.ACTIVE.value)
    )
    if after is not None:
        query = query.where(tuple_(Signal.created_at, Signal.id) > tuple_(*after))
    query = query.order_by(Signal.created_at, Signal.id).limit(limit)
    return list((await db.execute(query)).all())


def _is_current(bounds: CurrencyBounds) -> list[Any]:
    published = cast(func.timezone("UTC", Revision.published_at), Date)
    plausible = and_(Revision.published_at.is_not(None), published <= bounds.latest_allowed)
    # A basis with its own window comes first, as FreshnessPolicy.window_for.
    window_start = case(
        *(
            (Signal.event_date_basis == basis.value, start)
            for basis, start in bounds.basis_window_starts.items()
        ),
        *(
            (Signal.signal_type == kind.value, start)
            for kind, start in bounds.window_starts.items()
        ),
    )
    conditions = [
        Signal.lifecycle_status == SignalLifecycleStatus.ACTIVE.value,
        Signal.event_date.is_not(None),
        Signal.event_date <= bounds.latest_allowed,
        Signal.event_date >= window_start,
        not_(and_(plausible, Signal.event_date > published + bounds.future_skew_days)),
    ]
    if not bounds.allow_metadata_only_evidence:
        conditions.append(Signal.evidence_check != EvidenceCheck.PROVIDER_METADATA_ONLY.value)
    return conditions


async def current_evidence(
    db: AsyncSession, *, signals: list[tuple[UUID, UUID]]
) -> dict[UUID, list[Any]]:
    """Evidence per signal, for the signal's current revision only - at most
    MAX_EXCERPTS_PER_SIGNAL, the newest. (Re-reading an unchanged revision
    with a later classifier can add excerpts for it; storage keeps them
    all, a response stays bounded.)"""
    if not signals:
        return {}
    rows = await db.execute(
        select(
            Evidence.signal_id,
            Evidence.kind,
            Evidence.excerpt,
            Evidence.excerpt_purged_at,
            Evidence.matched_rule,
            Evidence.observed_at,
        )
        .where(tuple_(Evidence.signal_id, Evidence.revision_id).in_(signals))
        .order_by(Evidence.signal_id, Evidence.created_at, Evidence.id)
    )
    found: dict[UUID, list[Any]] = {}
    for row in rows:
        found.setdefault(row.signal_id, []).append(row)
    return {signal_id: kept[-MAX_EXCERPTS_PER_SIGNAL:] for signal_id, kept in found.items()}


async def coverage(db: AsyncSession, *, domain: str) -> list[Any]:
    rows = await db.execute(
        select(
            State.provider,
            State.last_attempt_at,
            State.last_attempt_outcome,
            State.last_failure_code,
            State.last_usable_at,
            State.last_complete_at,
        )
        .where(State.domain == domain)
        .order_by(State.provider)
    )
    return list(rows.all())
