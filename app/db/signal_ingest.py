"""Applying one provider's SignalBatch for one company (PR #7 Stage 2).

apply_signal_batch() runs inside the caller's transaction and does not
commit; the caller commits, or rolls back on any exception - which leaves
nothing behind, because everything below happens in that one transaction.
One transaction per (run, provider) batch: a provider failing to persist
never touches another provider's data.

Order of work, which is also the lock order (DESIGN.md section 11):

1. Transaction-local lock/statement timeouts (the PersistencePolicy PR #6
   uses), then the (domain, provider) state row, locked and fenced
   (signal_lease.lock_fenced_state): a superseded or expired lease is
   refused before anything is written. That lock serializes every batch for
   the pair; signals are keyed by provider-scoped source items, so nothing
   else in the batch can be contended by a batch for another pair except a
   shared source item.
2. The attempt row, keyed (run, provider, lease epoch) - a redelivered
   batch stops here as ALREADY_APPLIED.
3. Source items, present and gone together, in source_key order; each
   present item's revision right after its item.
4. Claims in identity order: signal upsert, its evidence, its lifecycle
   (created / reactivated).
5. Claim absence for items the classifier fully covered; then removals.
6. Source-registry rows (signal_sources), in source_key order.
7. The state row's last-attempt fields, and the lease release if asked.

Time - three different clocks, only one of which orders anything:
- observed_at: when the worker received the content, carried in the batch.
  It is the ordering key. A batch delivered late (a retry, a redelivery, a
  replay) keeps its original observed_at, so it can add history but never
  overtake a newer observation. It is clamped to the database clock read
  under the lock (never later), so a fast worker clock cannot place an
  observation ahead of a later manual action. A *slow* worker clock cannot
  be detected - workers must be clock-synced.
- persistence time (created_at, recorded_at, updated_at, last_attempt_at):
  when a row was written. Audit only; nothing is ordered by it.
- revision order: an item's current revision is the maximum of
  (observed_at, revision_hash) over its observations - a total order, so
  the result is the same whatever order batches commit in, ties included.
  A signal's head follows the same order over the observations that made
  its claim. Lifecycle changes are ordered by lifecycle_changed_at (the
  deciding observation's time, or the database clock for a manual action)
  plus the claim's last sighting; see app/domain/signal_lifecycle.py.

History. Revisions, evidence, absences, attempts and status events are only
inserted (ON CONFLICT DO NOTHING / observation-window updates); triggers in
the migration refuse anything else. A revision that is evidence for a claim
is never also counted as that claim's absence."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Text,
    and_,
    case,
    cast,
    exists,
    func,
    literal,
    literal_column,
    null,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import signal_lifecycle as lifecycle_db
from app.db import signal_sources as sources_db
from app.db.persist_error import classify_persist_error
from app.db.signal_lease import Lease, LeaseLostError, lock_fenced_state
from app.db.transaction_limits import bound_waits
from app.domain.job_board import DEFAULT_PERSISTENCE_POLICY, PersistencePolicy
from app.domain.signal_batch import (
    GoneObservation,
    ObservedItem,
    SignalApplyReport,
    SignalApplyStatus,
    SignalBatch,
)
from app.domain.signal_lifecycle import (
    DEFAULT_SOURCE_REMOVAL_POLICY,
    LifecycleEvent,
    LifecycleEventKind,
    SignalLifecycleStatus,
    SourceRemovalPolicy,
    removal_confirmed,
)
from app.domain.signal_outcomes import ProviderOutcome, SignalPersistErrorCode, from_persist_error
from app.domain.signals import SignalCandidate, SignalProvider, SourceItem
from app.models.company_signal import CompanySignal
from app.models.signal_collection_state import SignalCollectionState as State
from app.models.signal_evidence import SignalEvidence
from app.models.signal_provider_attempt import SignalProviderAttempt
from app.models.signal_source_absence import SignalSourceAbsence
from app.models.signal_source_item import SignalSourceItem as Item
from app.models.signal_source_revision import SignalSourceRevision as Revision

# RETURNING flag: true when the upsert inserted the row, false when it updated.
_INSERTED: Any = literal_column("(xmax = 0)").label("inserted")

# company_signals columns that follow the newest observation of the claim.
_HEAD_COLUMNS = (
    "current_revision_id",
    "claim_subject",
    "title",
    "description",
    "counterparty",
    "publisher_relation",
    "participant_basis",
    "matched_alias",
    "company_site",
    "claim_source",
    "evidence_check",
    "event_date",
    "event_date_precision",
    "event_date_basis",
    "event_date_evidence",
    "classifier_version",
)


@dataclass
class ApplyTally:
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

    def count(self, transition: Any) -> None:
        if transition is None:
            return
        if transition.current.status is SignalLifecycleStatus.ACTIVE:
            self.signals_reactivated += 1
        elif transition.previous.status is SignalLifecycleStatus.ACTIVE:
            self.signals_invalidated += 1


@dataclass(frozen=True)
class SourceHead:
    """The stored source item and the revision one observation of it is."""

    item_id: UUID
    revision_id: UUID
    revision_hash: str
    observed_at: datetime


async def apply_signal_batch(
    db: AsyncSession,
    *,
    lease: Lease,
    batch: SignalBatch,
    release_lease: bool = False,
    persistence: PersistencePolicy = DEFAULT_PERSISTENCE_POLICY,
    removal: SourceRemovalPolicy = DEFAULT_SOURCE_REMOVAL_POLICY,
) -> SignalApplyReport:
    """Raises LeaseLostError (nothing written) if the lease is not this
    holder's live lease; any database error (including a lock or statement
    timeout) propagates for the caller's rollback."""
    if (batch.domain, batch.provider) != (lease.domain, lease.provider):
        raise ValueError("the batch is for a different domain or provider than the lease")

    await bound_waits(db, persistence)
    # A redelivery of a batch this lease already applied is idempotent
    # success - checked before the lease's liveness, since applying it may
    # well have released the lease.
    if await _already_applied(db, lease):
        return SignalApplyReport(status=SignalApplyStatus.ALREADY_APPLIED)
    now = await lock_fenced_state(db, lease)
    attempt_id = await _record_attempt(db, lease, batch, now)
    if attempt_id is None:
        return SignalApplyReport(status=SignalApplyStatus.ALREADY_APPLIED)

    tally = ApplyTally()
    heads: dict[str, SourceHead] = {}
    removed: list[tuple[UUID, datetime]] = []
    entries: list[tuple[str, ObservedItem | GoneObservation]] = [
        *((item.source.source_key, item) for item in batch.items),
        *((gone.source_key, gone) for gone in batch.gone),
    ]
    for key, entry in sorted(entries, key=lambda pair: pair[0]):
        if isinstance(entry, ObservedItem):
            heads[key] = await observe_source(
                db, entry.source, attempt_id=attempt_id, now=now, tally=tally
            )
        else:
            confirmed = await _record_gone(db, entry, attempt_id, now, removal, tally)
            if confirmed is not None:
                removed.append(confirmed)

    claims = sorted(
        (
            (candidate, heads[item.source.source_key])
            for item in batch.items
            for candidate in item.candidates
        ),
        key=lambda pair: pair[0].identity_key,
    )
    seen: defaultdict[str, set[UUID]] = defaultdict(set)
    for candidate, head in claims:
        signal_id = await observe_claim(
            db, candidate, head, attempt_id=attempt_id, run_id=lease.run_id, tally=tally
        )
        seen[candidate.source.source_key].add(signal_id)

    for item in sorted(batch.items, key=lambda observed: observed.source.source_key):
        if item.classification_complete:
            key = item.source.source_key
            await apply_claim_absence(
                db,
                head=heads[key],
                seen=seen[key],
                domain=batch.domain,
                classifier_version=batch.classifier_version,
                run_id=lease.run_id,
                tally=tally,
            )
    for item_id, removed_at in removed:
        await apply_removal(db, item_id, removed_at, run_id=lease.run_id, tally=tally)

    tally.sources_registered = await sources_db.upsert_sources(
        db, domain=batch.domain, provider=batch.provider, sources=batch.sources, now=now
    )
    await _update_state(db, lease, batch, now, release_lease)
    return SignalApplyReport(status=SignalApplyStatus.APPLIED, **asdict(tally))


async def _already_applied(db: AsyncSession, lease: Lease) -> bool:
    found = await db.scalar(
        select(SignalProviderAttempt.id).where(
            SignalProviderAttempt.signal_run_id == lease.run_id,
            SignalProviderAttempt.provider == lease.provider.value,
            SignalProviderAttempt.lease_epoch == lease.epoch,
        )
    )
    return found is not None


async def _record_attempt(
    db: AsyncSession, lease: Lease, batch: SignalBatch, now: datetime
) -> UUID | None:
    return await db.scalar(
        insert(SignalProviderAttempt)
        .values(
            signal_run_id=lease.run_id,
            domain=batch.domain,
            provider=batch.provider.value,
            lease_epoch=lease.epoch,
            started_at=min(batch.started_at, now),
            outcome=batch.outcome.value,
            failure_code=batch.failure_code.value if batch.failure_code else None,
            classifier_version=batch.classifier_version,
            stats=asdict(batch.stats),
        )
        .on_conflict_do_nothing(constraint="signal_provider_attempts_run_provider_epoch_key")
        .returning(SignalProviderAttempt.id)
    )


async def observe_source(
    db: AsyncSession,
    source: SourceItem,
    *,
    attempt_id: UUID | None,
    now: datetime,
    tally: ApplyTally,
) -> SourceHead:
    """Upsert the source item and its revision for one observation, clamped
    to `now` (the database clock). `attempt_id` is None outside a company
    run (a feed intake has no provider attempt)."""
    observed_at = min(source.observed_at, now)
    stmt = insert(Item).values(
        provider=source.provider.value,
        source_key=source.source_key,
        normalized_url=source.normalized_url,
        kind=source.kind.value,
        publisher_host=source.publisher_host,
        first_observed_at=observed_at,
        last_observed_at=observed_at,
        current_revision_hash=source.revision_hash,
    )
    new, old = stmt.excluded, Item.__table__.c
    item_id: UUID = await db.scalar(  # type: ignore[assignment]
        stmt.on_conflict_do_update(
            constraint="signal_source_items_provider_source_key_key",
            set_={
                "first_observed_at": func.least(old.first_observed_at, new.first_observed_at),
                "last_observed_at": func.greatest(old.last_observed_at, new.last_observed_at),
                "current_revision_hash": case(
                    (
                        _later(
                            new.last_observed_at,
                            new.current_revision_hash,
                            old.last_observed_at,
                            old.current_revision_hash,
                        ),
                        new.current_revision_hash,
                    ),
                    else_=old.current_revision_hash,
                ),
                # Seen present after it was declared removed: it is back.
                "removed_at": case(
                    (
                        and_(old.removed_at.is_not(None), new.last_observed_at > old.removed_at),
                        null(),
                    ),
                    else_=old.removed_at,
                ),
            },
        ).returning(Item.id)
    )
    tally.items_upserted += 1

    published = source.published_at
    rev = insert(Revision).values(
        source_item_id=item_id,
        revision_hash=source.revision_hash,
        kind=source.kind.value,
        observed_url=source.url,
        title=source.title,
        published_at=published.value if published else None,
        published_at_source=published.source.value if published else None,
        provider_seen_at=source.provider_seen_at,
        first_observed_at=observed_at,
        last_observed_at=observed_at,
        first_attempt_id=attempt_id,
    )
    # Content is immutable: a known hash only widens its observation window.
    row = (
        await db.execute(
            rev.on_conflict_do_update(
                constraint="signal_source_revisions_item_hash_key",
                set_={
                    "first_observed_at": func.least(
                        Revision.first_observed_at, rev.excluded.first_observed_at
                    ),
                    "last_observed_at": func.greatest(
                        Revision.last_observed_at, rev.excluded.last_observed_at
                    ),
                },
            ).returning(Revision.id, _INSERTED)
        )
    ).one()
    if row.inserted:
        tally.revisions_created += 1
    return SourceHead(
        item_id=item_id,
        revision_id=row.id,
        revision_hash=source.revision_hash,
        observed_at=observed_at,
    )


async def observe_claim(
    db: AsyncSession,
    candidate: SignalCandidate,
    head: SourceHead,
    *,
    attempt_id: UUID | None,
    run_id: UUID | None,
    tally: ApplyTally,
) -> UUID:
    """Upsert one claim seen in the revision `head` is, with its evidence and
    its lifecycle (created, or re-observed and maybe reactivated)."""
    observed_at = head.observed_at
    stmt = insert(CompanySignal).values(
        **_signal_values(candidate, head),
        lifecycle_status=SignalLifecycleStatus.ACTIVE.value,
        lifecycle_changed_at=observed_at,
        first_observed_at=observed_at,
        last_observed_at=observed_at,
        created_run_id=run_id,
    )
    new, old = stmt.excluded, CompanySignal.__table__.c
    # The conflicting row's current revision hash. Written out explicitly:
    # inside ON CONFLICT DO UPDATE, SQLAlchemy does not correlate a subquery
    # with the target row (it emits a cross join).
    current_hash: Any = literal_column(
        "(SELECT r.revision_hash FROM sourcing.signal_source_revisions r "
        "WHERE r.id = sourcing.company_signals.current_revision_id)"
    )
    newer = _later(
        new.last_observed_at, literal(head.revision_hash), old.last_observed_at, current_hash
    )
    set_: dict[str, Any] = {
        column: case((newer, new[column]), else_=old[column]) for column in _HEAD_COLUMNS
    }
    set_.update(
        first_observed_at=func.least(old.first_observed_at, new.first_observed_at),
        last_observed_at=func.greatest(old.last_observed_at, new.last_observed_at),
        updated_at=func.clock_timestamp(),
    )
    row = (
        await db.execute(
            stmt.on_conflict_do_update(
                constraint="company_signals_identity_key", set_=set_
            ).returning(*lifecycle_db.LIFECYCLE_COLUMNS, _INSERTED)
        )
    ).one()

    if row.inserted:
        tally.signals_created += 1
        await lifecycle_db.record_event(
            db,
            signal_id=row.id,
            kind=LifecycleEventKind.CLAIM_OBSERVED,
            from_status=None,
            to_status=SignalLifecycleStatus.ACTIVE,
            reason=None,
            observed_at=observed_at,
            actor=lifecycle_db.Actor.SYSTEM,
            run_id=run_id,
        )
    else:
        tally.signals_reobserved += 1
        tally.count(
            await lifecycle_db.apply_event(
                db,
                row=row,
                event=LifecycleEvent(LifecycleEventKind.CLAIM_OBSERVED, observed_at),
                actor=lifecycle_db.Actor.SYSTEM,
                run_id=run_id,
            )
        )

    for excerpt in candidate.evidence:
        added = await db.scalar(
            insert(SignalEvidence)
            .values(
                signal_id=row.id,
                source_item_id=head.item_id,
                revision_id=head.revision_id,
                kind=excerpt.kind.value,
                excerpt=excerpt.text,
                excerpt_sha256=excerpt.text_sha256,
                matched_rule=excerpt.matched_rule,
                observed_at=observed_at,
                attempt_id=attempt_id,
            )
            .on_conflict_do_nothing(constraint="signal_evidence_identity_key")
            .returning(SignalEvidence.id)
        )
        tally.evidence_added += added is not None
    signal_id: UUID = row.id
    return signal_id


def _later(new_at: Any, new_hash: Any, old_at: Any, old_hash: Any) -> Any:
    """(new_at, new_hash) > (old_at, old_hash): the total order on
    observations. The hash only breaks exact time ties, deterministically."""
    return or_(new_at > old_at, and_(new_at == old_at, new_hash > old_hash))


def _signal_values(candidate: SignalCandidate, head: SourceHead) -> dict[str, Any]:
    identity, event_date = candidate.identity, candidate.event_date
    return {
        "domain": candidate.domain,
        "signal_type": candidate.signal_type.value,
        "claim_role": candidate.claim_role.value if candidate.claim_role else None,
        "claim_key": candidate.claim_key,
        "claim_subject": candidate.claim_subject,
        "source_item_id": head.item_id,
        "current_revision_id": head.revision_id,
        "title": candidate.title,
        "description": candidate.description,
        "counterparty": candidate.counterparty,
        "publisher_relation": identity.publisher_relation.value,
        "participant_basis": identity.participant_basis.value,
        "matched_alias": identity.matched_alias,
        "company_site": identity.company_site,
        "claim_source": candidate.claim_source.value,
        "evidence_check": candidate.evidence_check.value,
        "independent_verification": candidate.independent_verification.value,
        "event_date": event_date.start if event_date else None,
        "event_date_precision": event_date.precision.value if event_date else None,
        "event_date_basis": event_date.basis.value if event_date else None,
        "event_date_evidence": event_date.evidence if event_date else None,
        "classifier_version": candidate.classifier_version,
    }


async def apply_claim_absence(
    db: AsyncSession,
    *,
    head: SourceHead,
    seen: set[UUID],
    domain: str | None,
    classifier_version: str,
    run_id: UUID | None,
    tally: ApplyTally,
) -> None:
    """Signals from this item - for `domain`, or for any domain when None -
    that the same classifier version, over the whole revision `head` is, did
    not produce again (`seen` holds the ones it did). A signal whose evidence
    already includes this very revision is skipped: one revision is never
    both evidence for a claim and its absence."""
    query = select(*lifecycle_db.LIFECYCLE_COLUMNS).where(
        CompanySignal.source_item_id == head.item_id,
        CompanySignal.classifier_version == classifier_version,
        ~exists().where(
            SignalEvidence.signal_id == CompanySignal.id,
            SignalEvidence.revision_id == head.revision_id,
        ),
    )
    if domain is not None:
        query = query.where(CompanySignal.domain == domain)
    if seen:
        query = query.where(CompanySignal.id.not_in(seen))
    rows = (await db.execute(query.order_by(CompanySignal.id).with_for_update())).all()
    event = LifecycleEvent(LifecycleEventKind.CLAIM_ABSENT_FROM_REVISION, head.observed_at)
    for row in rows:
        tally.count(
            await lifecycle_db.apply_event(
                db, row=row, event=event, actor=lifecycle_db.Actor.SYSTEM, run_id=run_id
            )
        )


async def _record_gone(
    db: AsyncSession,
    gone: GoneObservation,
    attempt_id: UUID,
    now: datetime,
    policy: SourceRemovalPolicy,
    tally: ApplyTally,
) -> tuple[UUID, datetime] | None:
    """Record the 404/410 and say whether it confirms a removal. An item
    never seen present has nothing to remove and records nothing."""
    item = (
        await db.execute(
            select(Item.id, Item.last_observed_at, Item.removed_at)
            .where(Item.provider == gone.provider.value, Item.source_key == gone.source_key)
            .with_for_update()
        )
    ).one_or_none()
    if item is None:
        return None
    added = await db.scalar(
        insert(SignalSourceAbsence)
        .values(
            source_item_id=item.id,
            attempt_id=attempt_id,
            http_status=gone.status_code,
            observed_at=min(gone.observed_at, now),
        )
        .on_conflict_do_nothing(constraint="signal_source_absences_item_attempt_key")
        .returning(SignalSourceAbsence.id)
    )
    tally.absences_recorded += added is not None
    if item.removed_at is not None:
        return None

    gone_times = list(
        await db.scalars(
            select(SignalSourceAbsence.observed_at).where(
                SignalSourceAbsence.source_item_id == item.id,
                SignalSourceAbsence.observed_at > item.last_observed_at,
            )
        )
    )
    if not removal_confirmed(gone_times, last_present_at=item.last_observed_at, policy=policy):
        return None
    removed_at = max(gone_times)
    await db.execute(update(Item).where(Item.id == item.id).values(removed_at=removed_at))
    tally.sources_removed += 1
    return item.id, removed_at


async def remove_source(
    db: AsyncSession, *, provider: SignalProvider, source_key: str, removed_at: datetime
) -> UUID | None:
    """Mark a source item removed on its provider's own word (a post the
    site reports deleted), with no absence threshold. The item's id, or None
    when it was never stored or is already removed."""
    removed: UUID | None = await db.scalar(
        update(Item)
        .where(
            Item.provider == provider.value,
            Item.source_key == source_key,
            Item.removed_at.is_(None),
        )
        .values(removed_at=removed_at)
        .returning(Item.id)
    )
    return removed


async def apply_removal(
    db: AsyncSession,
    item_id: UUID,
    removed_at: datetime,
    *,
    run_id: UUID | None,
    tally: ApplyTally,
) -> None:
    """Invalidate every signal from a removed item (source_removed)."""
    rows = (
        await db.execute(
            select(*lifecycle_db.LIFECYCLE_COLUMNS)
            .where(CompanySignal.source_item_id == item_id)
            .order_by(CompanySignal.id)
            .with_for_update()
        )
    ).all()
    event = LifecycleEvent(LifecycleEventKind.SOURCE_REMOVAL_CONFIRMED, removed_at)
    for row in rows:
        tally.count(
            await lifecycle_db.apply_event(
                db, row=row, event=event, actor=lifecycle_db.Actor.SYSTEM, run_id=run_id
            )
        )


async def _update_state(
    db: AsyncSession, lease: Lease, batch: SignalBatch, now: datetime, release_lease: bool
) -> None:
    started_at = min(batch.started_at, now)
    usable = batch.usable
    complete = batch.outcome in (ProviderOutcome.SUCCEEDED, ProviderOutcome.NO_SOURCES)
    values: dict[str, Any] = {
        "last_attempt_at": now,
        "last_attempt_run_id": lease.run_id,
        "last_attempt_outcome": batch.outcome.value,
        "last_failure_code": batch.failure_code.value if batch.failure_code else None,
        "consecutive_failures": 0 if usable else State.consecutive_failures + 1,
        "updated_at": func.clock_timestamp(),
    }
    if usable:
        values["last_usable_at"] = func.greatest(State.last_usable_at, started_at)
    if complete:
        values["last_complete_at"] = func.greatest(State.last_complete_at, started_at)
    if release_lease:
        values["lease_expires_at"] = func.clock_timestamp()
    identity = batch.company_identity
    if identity is not None:
        observed_at = min(identity.observed_at, now)
        newer = or_(State.identity_observed_at.is_(None), State.identity_observed_at < observed_at)
        values["company_site"] = case((newer, identity.site), else_=State.company_site)
        values["company_names"] = case(
            (newer, cast(list(identity.names), ARRAY(Text))), else_=State.company_names
        )
        values["identity_observed_at"] = case(
            (newer, observed_at), else_=State.identity_observed_at
        )
    await db.execute(
        update(State)
        .where(State.domain == lease.domain, State.provider == lease.provider.value)
        .values(**values)
    )


def classify_signal_persist_error(exc: BaseException) -> tuple[SignalPersistErrorCode, str | None]:
    """(code, sqlstate) for a failed apply - the only things a caller may log
    or report (database error text can echo excerpts and titles). Lease loss
    is its own code; everything else goes through the PR #6 classifier."""
    if isinstance(exc, LeaseLostError):
        return SignalPersistErrorCode.LEASE_LOST, None
    code, sqlstate = classify_persist_error(exc)
    return from_persist_error(code), sqlstate
