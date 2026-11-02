"""The first-party source registry and stored-discovery reuse (PR #7
Stage 3, DESIGN.md section 6).

- upsert_sources: called by app/db/signal_ingest.apply_signal_batch inside
  the fenced batch transaction - never on its own - and order-safe like
  every other head column: the fetch outcome and failure streak follow the
  newest fetch, never a late, older one.
- load_sources / reusable_discovery: reads the next run's caller does
  before collecting. reusable_discovery reads this service's own
  research_runs.discovery_result (read-only; no FK, no write, no import of
  the research services) and returns None on any doubt - stale, another
  schema version, or a payload that does not parse - so the provider falls
  back to its own reduced discovery."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.discovery_result import from_dict
from app.db.transaction_limits import positive_interval
from app.domain.signal_batch import (
    CompanyIdentity,
    RegisteredSource,
    SourceRegistration,
    SourceRegistryKind,
)
from app.domain.signals import SignalProvider
from app.domain.website_discovery import WebsiteDiscoveryResult
from app.models.research_run import ResearchRun
from app.models.signal_collection_state import SignalCollectionState as State
from app.models.signal_source import SignalSource

logger = logging.getLogger(__name__)


async def upsert_sources(
    db: AsyncSession,
    *,
    domain: str,
    provider: SignalProvider,
    sources: tuple[SourceRegistration, ...],
    now: datetime,
) -> int:
    for source in sorted(sources, key=lambda registration: registration.source_key):
        observed_at = min(source.observed_at, now)
        fetched_at = observed_at if source.fetched else None
        outcome = (
            (source.fetch_outcome.value if source.fetch_outcome else "ok")
            if source.fetched
            else None
        )
        stmt = insert(SignalSource).values(
            domain=domain,
            provider=provider.value,
            source_key=source.source_key,
            normalized_url=source.normalized_url,
            kind=source.kind.value,
            site=source.site,
            found_via=source.found_via.value,
            first_found_at=observed_at,
            last_found_at=observed_at,
            last_fetched_at=fetched_at,
            last_fetch_outcome=outcome,
            consecutive_failures=1 if source.fetch_outcome else 0,
        )
        new, old = stmt.excluded, SignalSource.__table__.c
        newer_fetch = and_(
            new.last_fetched_at.is_not(None),
            or_(old.last_fetched_at.is_(None), new.last_fetched_at > old.last_fetched_at),
        )
        await db.execute(
            stmt.on_conflict_do_update(
                constraint="signal_sources_identity_key",
                set_={
                    "first_found_at": func.least(old.first_found_at, new.first_found_at),
                    "last_found_at": func.greatest(old.last_found_at, new.last_found_at),
                    "last_fetched_at": case(
                        (newer_fetch, new.last_fetched_at), else_=old.last_fetched_at
                    ),
                    "last_fetch_outcome": case(
                        (newer_fetch, new.last_fetch_outcome), else_=old.last_fetch_outcome
                    ),
                    "consecutive_failures": case(
                        (and_(newer_fetch, new.last_fetch_outcome == "ok"), 0),
                        (newer_fetch, old.consecutive_failures + 1),
                        else_=old.consecutive_failures,
                    ),
                    "updated_at": func.clock_timestamp(),
                },
            )
        )
    return len(sources)


async def load_identity(db: AsyncSession, *, domain: str) -> CompanyIdentity | None:
    """The company identity first-party last observed (site + its own
    names), or None if it never has."""
    row = (
        await db.execute(
            select(State.company_site, State.company_names, State.identity_observed_at).where(
                State.domain == domain, State.provider == SignalProvider.FIRST_PARTY.value
            )
        )
    ).one_or_none()
    if row is None or row.company_site is None or row.identity_observed_at is None:
        return None
    return CompanyIdentity(
        site=row.company_site,
        names=tuple(row.company_names),
        observed_at=row.identity_observed_at,
    )


async def load_sources(
    db: AsyncSession, *, domain: str, provider: SignalProvider
) -> list[RegisteredSource]:
    """Feeds first, then the healthiest and most recently found."""
    rows = await db.execute(
        select(
            SignalSource.normalized_url,
            SignalSource.kind,
            SignalSource.site,
            SignalSource.consecutive_failures,
        )
        .where(
            SignalSource.domain == domain,
            SignalSource.provider == provider.value,
            SignalSource.paused_at.is_(None),
        )
        .order_by(
            case((SignalSource.kind == SourceRegistryKind.FEED.value, 0), else_=1),
            SignalSource.consecutive_failures,
            SignalSource.last_found_at.desc(),
            SignalSource.source_key,
        )
    )
    return [
        RegisteredSource(
            normalized_url=row.normalized_url,
            kind=SourceRegistryKind(row.kind),
            site=row.site,
            consecutive_failures=row.consecutive_failures,
        )
        for row in rows
    ]


async def reusable_discovery(
    db: AsyncSession, *, domain: str, max_age: timedelta
) -> WebsiteDiscoveryResult | None:
    payload = await db.scalar(
        select(ResearchRun.discovery_result)
        .where(
            ResearchRun.domain == domain,
            ResearchRun.status == "completed",
            ResearchRun.discovery_result.is_not(None),
            ResearchRun.completed_at >= func.clock_timestamp() - positive_interval(max_age),
        )
        .order_by(ResearchRun.completed_at.desc())
        .limit(1)
    )
    if payload is None:
        return None
    try:
        return from_dict(payload)
    except (ValueError, KeyError, TypeError):
        # Another schema version or a malformed payload: not worth trusting.
        logger.warning("signals.stored_discovery_unusable")
        return None
