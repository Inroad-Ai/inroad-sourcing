"""Mentions and identity resolutions in Postgres (app/db/signal_identity.py
and migration 370d96a80107): replays add nothing, the newest decision is
current, and the database itself refuses rewriting history or resolving
without proof. Each test runs in a transaction that is rolled back."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import signal_identity as identity_db
from app.domain.signal_identity import (
    Mention,
    MentionLink,
    ProofKind,
    ProofStep,
    Resolution,
    ResolutionMethod,
    ResolutionStatus,
)
from app.domain.signals import SignalProvider, SourceKind
from app.models.signal_source_item import SignalSourceItem
from app.models.signal_source_revision import SignalSourceRevision
from tests.signal_helpers import sha

pytestmark = pytest.mark.asyncio

DECIDED = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
MENTION = Mention(
    "Acme",
    links=(
        MentionLink("https://acme.test/", "acme.test"),
        MentionLink("https://jobs.lever.co/acme", "jobs.lever.co", "lever", "acme"),
    ),
)
PROOF = (
    ProofStep(ProofKind.ITEM_LINK, "https://acme.test/"),
    ProofStep(ProofKind.SITE_NAME, "Acme"),
)


def resolved(at: datetime = DECIDED, domain: str = "acme.test") -> Resolution:
    return Resolution(
        status=ResolutionStatus.RESOLVED,
        method=ResolutionMethod.ITEM_LINK_SITE_NAME,
        decided_at=at,
        resolver_version="v1",
        domain=domain,
        proof=PROOF,
    )


async def hn_item(db: AsyncSession) -> tuple[uuid.UUID, uuid.UUID]:
    """A stored HN post and its first revision: (source_item_id, revision_id)."""
    item_number = uuid.uuid4().int % 10**9
    url = f"https://news.ycombinator.com/item?id={item_number}"
    revision_hash = sha(url)
    observed = datetime.now(UTC)
    item_id = await db.scalar(
        insert(SignalSourceItem)
        .values(
            provider=SignalProvider.HN_HIRING.value,
            source_key=sha(f"url:{url}"),
            normalized_url=url,
            kind=SourceKind.COMMUNITY_POST.value,
            publisher_host="news.ycombinator.com",
            first_observed_at=observed,
            last_observed_at=observed,
            current_revision_hash=revision_hash,
        )
        .returning(SignalSourceItem.id)
    )
    revision_id = await db.scalar(
        insert(SignalSourceRevision)
        .values(
            source_item_id=item_id,
            revision_hash=revision_hash,
            kind=SourceKind.COMMUNITY_POST.value,
            observed_url=url,
            title="Acme | Engineer | Remote",
            first_observed_at=observed,
            last_observed_at=observed,
        )
        .returning(SignalSourceRevision.id)
    )
    assert item_id is not None and revision_id is not None
    return item_id, revision_id


async def mention_id(db: AsyncSession) -> uuid.UUID:
    item_id, revision_id = await hn_item(db)
    return await identity_db.record_mention(
        db, source_item_id=item_id, revision_id=revision_id, mention=MENTION
    )


async def decide(db: AsyncSession, mention: uuid.UUID, decision: Resolution) -> uuid.UUID:
    return await identity_db.record_resolution(db, mention_id=mention, resolution=decision)


async def current(db: AsyncSession, mention: uuid.UUID) -> identity_db.StoredResolution | None:
    return await identity_db.current_resolution(db, mention_id=mention)


async def refused(db: AsyncSession, sql: str, **params) -> str:
    """The SQLSTATE the database answers `sql` with."""
    with pytest.raises(DBAPIError) as error:
        async with db.begin_nested():
            await db.execute(text(sql), params)
    return str(getattr(error.value.orig, "sqlstate", ""))


# --- mentions -------------------------------------------------------------------------


async def test_a_mention_is_stored_once_per_revision(db_session):
    item_id, revision_id = await hn_item(db_session)
    first = await identity_db.record_mention(
        db_session, source_item_id=item_id, revision_id=revision_id, mention=MENTION
    )
    again = await identity_db.record_mention(
        db_session,
        source_item_id=item_id,
        revision_id=revision_id,
        mention=Mention(" ACME ", links=MENTION.links),
    )
    other = await identity_db.record_mention(
        db_session, source_item_id=item_id, revision_id=revision_id, mention=Mention("Globex")
    )
    assert first == again != other

    (links,) = (
        await db_session.execute(
            text("SELECT links FROM sourcing.signal_mentions WHERE id = :id"), {"id": first}
        )
    ).one()
    assert links == [
        {"url": "https://acme.test/", "host": "acme.test", "board_provider": None,
         "board_token": None},
        {"url": "https://jobs.lever.co/acme", "host": "jobs.lever.co",
         "board_provider": "lever", "board_token": "acme"},
    ]  # fmt: skip


async def test_a_mention_cannot_cite_another_items_revision(db_session):
    item_id, _ = await hn_item(db_session)
    _, other_revision = await hn_item(db_session)
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await identity_db.record_mention(
                db_session, source_item_id=item_id, revision_id=other_revision, mention=MENTION
            )


async def test_mentions_are_history(db_session):
    stored = await mention_id(db_session)
    update = "UPDATE sourcing.signal_mentions SET name = 'Globex' WHERE id = :id"
    delete = "DELETE FROM sourcing.signal_mentions WHERE id = :id"
    assert await refused(db_session, update, id=stored) == "55000"
    assert await refused(db_session, delete, id=stored) == "55000"


# --- resolutions ----------------------------------------------------------------------


async def test_no_decision_yet_is_none(db_session):
    assert await current(db_session, await mention_id(db_session)) is None


async def test_the_newest_decision_is_the_current_one(db_session):
    stored = await mention_id(db_session)
    rejected = Resolution(
        status=ResolutionStatus.REJECTED,
        method=ResolutionMethod.ITEM_LINK_SITE_NAME,
        decided_at=DECIDED + timedelta(days=1),
        resolver_version="v2",
        domain="acme.test",
    )
    first = await decide(db_session, stored, resolved())
    latest = await decide(db_session, stored, rejected)

    now = await current(db_session, stored)

    assert first != latest
    assert now is not None
    assert (now.id, now.mention_id) == (latest, stored)
    assert now.resolution == rejected


async def test_a_resolved_decision_round_trips_with_its_proof(db_session):
    stored = await mention_id(db_session)
    await decide(db_session, stored, resolved())
    now = await current(db_session, stored)
    assert now is not None and now.resolution == resolved()


async def test_a_replayed_decision_adds_nothing_and_the_first_stands(db_session):
    stored = await mention_id(db_session)
    first = await decide(db_session, stored, resolved())
    replay = await decide(db_session, stored, resolved(domain="globex.test"))
    now = await current(db_session, stored)
    assert replay == first
    assert now is not None and now.resolution.domain == "acme.test"


async def test_the_database_refuses_a_resolution_without_proof(db_session):
    stored = await mention_id(db_session)
    sql = (
        "INSERT INTO sourcing.signal_identity_resolutions "
        "(mention_id, status, method, domain, proof, resolver_version, decided_at) "
        "VALUES (:m, 'resolved', 'item_link_site_name', :d, '[]'::jsonb, 'v1', now())"
    )
    assert await refused(db_session, sql, m=stored, d="acme.test") == "23514"
    assert await refused(db_session, sql, m=stored, d=None) == "23514"


async def test_resolutions_are_history(db_session):
    stored = await mention_id(db_session)
    decision = await decide(db_session, stored, resolved())
    update = "UPDATE sourcing.signal_identity_resolutions SET domain = 'x.test' WHERE id = :id"
    delete = "DELETE FROM sourcing.signal_identity_resolutions WHERE id = :id"
    assert await refused(db_session, update, id=decision) == "55000"
    assert await refused(db_session, delete, id=decision) == "55000"
    assert await refused(db_session, "TRUNCATE sourcing.signal_identity_resolutions") == "55000"
