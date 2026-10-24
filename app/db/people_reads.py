"""Read queries behind GET /v1/company-people (PR #8 Stage 5). Read-only;
everything that decides what may be served - currency, listing status,
suppression - is applied by app/services/people_api.py on top of these.

Every query is bounded by an observation cutoff the caller passes (its
currency window, never longer than retention), so a row past retention
that the daily purge has not reached yet is never even loaded. Selection
is by domain and by ids from an earlier query; nothing here searches by
name, email or profile URL."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import exists, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.people_ingest import _listing_statuses
from app.domain.people import MAX_EXCERPTS_PER_TARGET, ListingStatus
from app.models.contact_channel import ContactChannel
from app.models.people_collection_state import PeopleCollectionState
from app.models.people_evidence import PeopleEvidence
from app.models.people_page import PeoplePage
from app.models.people_page_revision import PeoplePageRevision
from app.models.person import Person
from app.models.person_affiliation import PersonAffiliation
from app.models.person_role import PersonRole


@dataclass(frozen=True)
class PersonRow:
    id: UUID
    name_key: str
    display_name: str
    first_observed_at: datetime


@dataclass(frozen=True)
class AffiliationRow:
    id: UUID
    person_id: UUID
    kind: str
    first_observed_at: datetime
    last_observed_at: datetime


@dataclass(frozen=True)
class RoleRow:
    id: UUID
    affiliation_id: UUID
    title: str
    title_key: str
    function: str
    seniority: str
    lexicon_version: str
    first_observed_at: datetime
    last_observed_at: datetime


@dataclass(frozen=True)
class ChannelRow:
    id: UUID
    person_id: UUID | None
    subject: str
    kind: str
    value: str
    value_key: str
    origin: str
    verification: str
    first_observed_at: datetime
    last_observed_at: datetime


@dataclass(frozen=True)
class EvidenceRow:
    target_id: UUID
    page_url: str
    observed_at: datetime
    method: str
    excerpt: str


@dataclass(frozen=True)
class CoverageRow:
    provider: str
    last_attempt_at: datetime | None
    last_attempt_outcome: str | None
    last_failure_code: str | None
    last_usable_at: datetime | None
    last_complete_at: datetime | None


async def persons_page(
    db: AsyncSession,
    *,
    domain: str,
    observed_since: datetime,
    after: tuple[datetime, UUID] | None,
    limit: int,
) -> list[PersonRow]:
    """Up to limit + 1 people of `domain` with an affiliation observed since
    the cutoff, keyset-ordered by (first_observed_at, id)."""
    stmt = (
        select(Person.id, Person.name_key, Person.display_name, Person.first_observed_at)
        .where(
            Person.domain == domain,
            exists().where(
                PersonAffiliation.person_id == Person.id,
                PersonAffiliation.last_observed_at >= observed_since,
            ),
        )
        .order_by(Person.first_observed_at, Person.id)
        .limit(limit + 1)
    )
    if after is not None:
        stmt = stmt.where(tuple_(Person.first_observed_at, Person.id) > tuple_(*after))
    return [PersonRow(**row._mapping) for row in await db.execute(stmt)]


async def affiliations(
    db: AsyncSession, *, person_ids: Sequence[UUID], observed_since: datetime
) -> list[AffiliationRow]:
    if not person_ids:
        return []
    rows = await db.execute(
        select(
            PersonAffiliation.id,
            PersonAffiliation.person_id,
            PersonAffiliation.kind,
            PersonAffiliation.first_observed_at,
            PersonAffiliation.last_observed_at,
        ).where(
            PersonAffiliation.person_id.in_(person_ids),
            PersonAffiliation.last_observed_at >= observed_since,
        )
    )
    return [AffiliationRow(**row._mapping) for row in rows]


async def roles(
    db: AsyncSession, *, affiliation_ids: Sequence[UUID], observed_since: datetime
) -> list[RoleRow]:
    if not affiliation_ids:
        return []
    rows = await db.execute(
        select(
            PersonRole.id,
            PersonRole.affiliation_id,
            PersonRole.title,
            PersonRole.title_key,
            PersonRole.function,
            PersonRole.seniority,
            PersonRole.lexicon_version,
            PersonRole.first_observed_at,
            PersonRole.last_observed_at,
        ).where(
            PersonRole.affiliation_id.in_(affiliation_ids),
            PersonRole.last_observed_at >= observed_since,
        )
    )
    return [RoleRow(**row._mapping) for row in rows]


_CHANNEL_COLUMNS = (
    ContactChannel.id,
    ContactChannel.person_id,
    ContactChannel.subject,
    ContactChannel.kind,
    ContactChannel.value,
    ContactChannel.value_key,
    ContactChannel.origin,
    ContactChannel.verification,
    ContactChannel.first_observed_at,
    ContactChannel.last_observed_at,
)


async def person_channels(
    db: AsyncSession, *, person_ids: Sequence[UUID], observed_since: datetime
) -> list[ChannelRow]:
    if not person_ids:
        return []
    rows = await db.execute(
        select(*_CHANNEL_COLUMNS).where(
            ContactChannel.subject == "person",
            ContactChannel.person_id.in_(person_ids),
            ContactChannel.last_observed_at >= observed_since,
        )
    )
    return [ChannelRow(**row._mapping) for row in rows]


async def company_channels(
    db: AsyncSession, *, domain: str, observed_since: datetime
) -> list[ChannelRow]:
    rows = await db.execute(
        select(*_CHANNEL_COLUMNS)
        .where(
            ContactChannel.subject == "company",
            ContactChannel.domain == domain,
            ContactChannel.last_observed_at >= observed_since,
        )
        .order_by(ContactChannel.first_observed_at, ContactChannel.id)
    )
    return [ChannelRow(**row._mapping) for row in rows]


_TARGETS: dict[str, Any] = {
    "affiliation": PeopleEvidence.affiliation_id,
    "role": PeopleEvidence.role_id,
    "channel": PeopleEvidence.channel_id,
}


async def evidence(
    db: AsyncSession, *, target: str, ids: Sequence[UUID], observed_since: datetime
) -> dict[UUID, list[EvidenceRow]]:
    """The newest MAX_EXCERPTS_PER_TARGET excerpts per target, from page
    revisions observed since the cutoff (older evidence is past retention)."""
    if not ids:
        return {}
    column = _TARGETS[target]
    ranked = (
        select(
            column.label("target_id"),
            PeoplePage.normalized_url.label("page_url"),
            PeoplePageRevision.last_observed_at.label("observed_at"),
            PeopleEvidence.method,
            PeopleEvidence.excerpt,
            func.row_number()
            .over(
                partition_by=column,
                order_by=(PeoplePageRevision.last_observed_at.desc(), PeopleEvidence.id),
            )
            .label("rank"),
        )
        .join(PeoplePageRevision, PeoplePageRevision.id == PeopleEvidence.revision_id)
        .join(PeoplePage, PeoplePage.id == PeoplePageRevision.page_id)
        .where(column.in_(ids), PeoplePageRevision.last_observed_at >= observed_since)
        .subquery()
    )
    rows = await db.execute(
        select(
            ranked.c.target_id,
            ranked.c.page_url,
            ranked.c.observed_at,
            ranked.c.method,
            ranked.c.excerpt,
        )
        .where(ranked.c.rank <= MAX_EXCERPTS_PER_TARGET)
        .order_by(ranked.c.target_id, ranked.c.rank)
    )
    found: dict[UUID, list[EvidenceRow]] = {}
    for row in rows:
        found.setdefault(row.target_id, []).append(EvidenceRow(**row._mapping))
    return found


async def listing_statuses(
    db: AsyncSession, *, domain: str, name_keys: Sequence[str]
) -> dict[str, ListingStatus]:
    """The same derivation the write path uses (DESIGN.md section 23.3)."""
    if not name_keys:
        return {}
    return await _listing_statuses(db, domain, name_keys)


async def coverage(db: AsyncSession, *, domain: str) -> list[CoverageRow]:
    rows = await db.execute(
        select(
            PeopleCollectionState.provider,
            PeopleCollectionState.last_attempt_at,
            PeopleCollectionState.last_attempt_outcome,
            PeopleCollectionState.last_failure_code,
            PeopleCollectionState.last_usable_at,
            PeopleCollectionState.last_complete_at,
        )
        .where(PeopleCollectionState.domain == domain)
        .order_by(PeopleCollectionState.provider)
    )
    return [CoverageRow(**row._mapping) for row in rows]
