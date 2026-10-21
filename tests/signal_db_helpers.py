"""Builders for the signal persistence tests (real Postgres).

Observation times are relative to the real clock: persistence clamps every
observation to the database clock, so a fixed future date would be moved.
Every test uses its own domain (`fresh_domain`), so tests that commit for
real can clean up after themselves by domain (`purge`), through the one
privileged path the migration leaves open: session_replication_role =
replica, which needs superuser (the local/CI test role is one)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.db import signal_lease as lease_db
from app.db import signal_run as run_db
from app.domain.signal_batch import GoneObservation, ObservedItem, SignalBatch
from app.domain.signal_outcomes import ProviderOutcome
from app.domain.signals import (
    ClaimRole,
    EvidenceExcerpt,
    EvidenceKind,
    IdentityAssessment,
    ParticipantBasis,
    PublisherRelation,
    SignalCandidate,
    SignalFailureCode,
    SignalProvider,
    SignalType,
    SourceItem,
    SourceKind,
)
from tests.signal_helpers import sha

FP = SignalProvider.FIRST_PARTY
LEASE = timedelta(minutes=5)


def ago(hours: float) -> datetime:
    return datetime.now(UTC) - timedelta(hours=hours)


def fresh_domain() -> str:
    return f"t{uuid.uuid4().hex[:12]}.test"


def item(
    domain: str,
    path: str = "news/series-b",
    *,
    revision: str = "r1",
    at: datetime | None = None,
    kind: SourceKind = SourceKind.WEB_PAGE,
    title: str = "Acme raises $40M",
) -> SourceItem:
    return SourceItem(
        provider=FP,
        kind=kind,
        url=f"https://www.{domain}/{path}?utm_source=x",
        normalized_url=f"https://{domain}/{path}",
        publisher_host=f"www.{domain}",
        title=title,
        observed_at=at or ago(2),
        revision_hash=sha(f"{domain}/{path}/{revision}"),
    )


def claim(
    source: SourceItem,
    domain: str,
    *,
    signal_type: SignalType = SignalType.FUNDING,
    role: ClaimRole | None = None,
    subject: str = "",
    excerpts: Sequence[str] = ("we raised our $40M Series B",),
    title: str = "Acme raises $40M",
    company_site: str | None = None,
) -> SignalCandidate:
    return SignalCandidate(
        domain=domain,
        signal_type=signal_type,
        identity=IdentityAssessment(
            domain=domain,
            publisher_relation=PublisherRelation.FIRST_PARTY,
            participant_basis=ParticipantBasis.FIRST_PERSON_STATEMENT,
            company_site=company_site or domain,
        ),
        source=source,
        title=title,
        claim_role=role,
        claim_subject=subject,
        evidence=tuple(
            EvidenceExcerpt(
                text=excerpt,
                # A feed entry has no body: its evidence is its summary.
                kind=EvidenceKind.SUMMARY
                if source.kind is SourceKind.FEED_ITEM
                else EvidenceKind.BODY_TEXT,
                matched_rule="funding.first_person",
                revision_hash=source.revision_hash,
            )
            for excerpt in excerpts
        ),
    )


def observed(source: SourceItem, *claims: SignalCandidate, complete: bool = True) -> ObservedItem:
    return ObservedItem(source=source, candidates=claims, classification_complete=complete)


def gone(domain: str, path: str = "news/series-b", *, at: datetime, status: int = 404):
    return GoneObservation(
        provider=FP,
        normalized_url=f"https://{domain}/{path}",
        status_code=status,
        observed_at=at,
    )


def batch(
    domain: str,
    *items: ObservedItem,
    gone_: Sequence[GoneObservation] = (),
    outcome: ProviderOutcome = ProviderOutcome.SUCCEEDED,
    failure_code: SignalFailureCode | None = None,
    started_at: datetime | None = None,
    **kwargs: Any,
) -> SignalBatch:
    return SignalBatch(
        domain=domain,
        provider=FP,
        outcome=outcome,
        failure_code=failure_code,
        started_at=started_at or ago(3),
        items=items,
        gone=tuple(gone_),
        **kwargs,
    )


async def new_run(db: AsyncSession, domain: str) -> uuid.UUID:
    run, _ = await run_db.create_or_get_existing(
        db, request_id=f"req-{uuid.uuid4().hex}", domain=domain
    )
    return run.id


async def leased(db: AsyncSession, domain: str, *, duration: timedelta = LEASE):
    """A new run holding the first-party lease for `domain`."""
    run_id = await new_run(db, domain)
    acquired = await lease_db.acquire_lease(
        db, domain=domain, provider=FP, run_id=run_id, duration=duration
    )
    assert acquired.lease is not None
    return acquired.lease


async def expire_lease(db: AsyncSession | AsyncConnection, domain: str) -> None:
    """Test-only: move the lease's expiry into the past instead of sleeping."""
    await db.execute(
        text(
            "UPDATE sourcing.signal_collection_states "
            "SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE domain = :d"
        ),
        {"d": domain},
    )


COUNTS = {
    "items": "SELECT count(*) FROM sourcing.signal_source_items WHERE normalized_url LIKE :like",
    "revisions": (
        "SELECT count(*) FROM sourcing.signal_source_revisions r "
        "JOIN sourcing.signal_source_items i ON i.id = r.source_item_id "
        "WHERE i.normalized_url LIKE :like"
    ),
    "signals": "SELECT count(*) FROM sourcing.company_signals WHERE domain = :d",
    "evidence": (
        "SELECT count(*) FROM sourcing.signal_evidence e "
        "JOIN sourcing.company_signals s ON s.id = e.signal_id WHERE s.domain = :d"
    ),
    "events": (
        "SELECT count(*) FROM sourcing.signal_status_events e "
        "JOIN sourcing.company_signals s ON s.id = e.signal_id WHERE s.domain = :d"
    ),
    "absences": (
        "SELECT count(*) FROM sourcing.signal_source_absences a "
        "JOIN sourcing.signal_source_items i ON i.id = a.source_item_id "
        "WHERE i.normalized_url LIKE :like"
    ),
    "attempts": "SELECT count(*) FROM sourcing.signal_provider_attempts WHERE domain = :d",
}


async def counts(db: AsyncSession | AsyncConnection, domain: str) -> dict[str, int]:
    params = {"d": domain, "like": f"https://{domain}/%"}
    return {
        name: (await db.execute(text(sql), params)).scalar_one() for name, sql in COUNTS.items()
    }


async def rows(db: AsyncSession | AsyncConnection, sql: str, **params: Any) -> list[Any]:
    return list((await db.execute(text(sql), params)).all())


_PURGE = (
    "DELETE FROM sourcing.signal_evidence WHERE signal_id IN "
    "(SELECT id FROM sourcing.company_signals WHERE domain = :d)",
    "DELETE FROM sourcing.signal_status_events WHERE signal_id IN "
    "(SELECT id FROM sourcing.company_signals WHERE domain = :d)",
    "DELETE FROM sourcing.company_signals WHERE domain = :d",
    "DELETE FROM sourcing.signal_source_absences WHERE source_item_id IN "
    "(SELECT id FROM sourcing.signal_source_items WHERE normalized_url LIKE :like)",
    "DELETE FROM sourcing.signal_source_revisions WHERE source_item_id IN "
    "(SELECT id FROM sourcing.signal_source_items WHERE normalized_url LIKE :like)",
    "DELETE FROM sourcing.signal_source_items WHERE normalized_url LIKE :like",
    "DELETE FROM sourcing.signal_provider_attempts WHERE domain = :d",
    "DELETE FROM sourcing.signal_sources WHERE domain = :d",
    "DELETE FROM sourcing.signal_collection_states WHERE domain = :d",
    "DELETE FROM sourcing.signal_runs WHERE domain = :d",
)


async def purge(connection: AsyncConnection, domain: str) -> None:
    """Remove a committed test domain's rows, children first. Replica mode
    skips the history guards (and FK checks - hence children first); it needs
    superuser, which is the point."""
    await connection.execute(text("SET LOCAL session_replication_role = replica"))
    for statement in _PURGE:
        await connection.execute(text(statement), {"d": domain, "like": f"https://{domain}/%"})
