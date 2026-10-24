"""Provider -> Stage 2 persistence, unchanged contracts (real Postgres and
a scripted site): batches persist as produced, repeated observations are
idempotent, an older observation never replaces newer state, ambiguous
pages persist no contact, and hints come back revalidated."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.people_hints import load_hints
from app.db.people_ingest import PeopleApplyStatus
from app.db.people_lease import release_lease
from app.domain.people_budget import PeopleBudget
from app.domain.people_policy import DEFAULT_PEOPLE_POLICY
from app.services.first_party_people import FirstPartyPeopleProvider
from tests.first_party_site import Site
from tests.people_corpus import TEAM_PAGE, card, grid, mailto, page
from tests.people_db_helpers import PeopleHarness

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def people(test_database_url):
    engine = create_async_engine(test_database_url)
    harness = PeopleHarness(engine)
    try:
        yield harness
    finally:
        await harness.cleanup()
        await engine.dispose()


def site_for(domain: str, team_html: str = TEAM_PAGE) -> Site:
    root = f"https://{domain}"
    s = Site()
    s.routes[f"{root}/robots.txt"] = Site().robots().routes["https://acme.test/robots.txt"]
    return s.html(f"{root}/", page('<a href="/team">Our Team</a>')).html(f"{root}/team", team_html)


async def collect(domain: str, site: Site, *, at: datetime | None = None, hints=None):
    provider = FirstPartyPeopleProvider(
        transport=site.transport(), clock=(lambda: at) if at else lambda: datetime.now(UTC)
    )
    return await provider.collect(
        domain=domain, budget=PeopleBudget(DEFAULT_PEOPLE_POLICY), hints=hints
    )


def team_for(domain: str) -> str:
    return TEAM_PAGE.replace("acme.test", domain)


async def test_a_collected_batch_persists_through_the_unchanged_contract(people):
    domain = people.domain()
    result = await collect(domain, site_for(domain, team_for(domain)))
    applied = await people.apply(await people.lease(domain), result.batch, report=result.report)
    assert applied.status is PeopleApplyStatus.APPLIED and applied.people_written == 7
    counts = await people.counts(domain)
    assert (counts["persons"], counts["pages"], counts["revisions"]) == (7, 1, 1)
    assert counts["channels"] == 3


async def test_repeated_observation_is_idempotent(people):
    domain = people.domain()
    s = site_for(domain, team_for(domain))
    first = await collect(domain, s)
    lease = await people.lease(domain)
    await people.apply(lease, first.batch, report=first.report, release=False)
    before = await people.counts(domain)
    again = await people.apply(lease, first.batch, report=first.report)
    assert again.status is PeopleApplyStatus.ALREADY_APPLIED
    async with people.session() as db:  # a replay writes nothing, release included
        await release_lease(db, lease=lease)
        await db.commit()
    second = await collect(domain, s)
    await people.apply(await people.lease(domain), second.batch, report=second.report)
    after = await people.counts(domain)
    assert {k: v for k, v in after.items() if k != "attempts"} == {
        k: v for k, v in before.items() if k != "attempts"
    }
    assert first.batch.pages[0].revision_hash == second.batch.pages[0].revision_hash


async def test_an_older_observation_never_replaces_newer_state(people):
    domain = people.domain()
    newer = await collect(domain, site_for(domain, team_for(domain)))
    await people.apply(await people.lease(domain), newer.batch, report=newer.report)
    old_page = team_for(domain).replace("Jane Doe", "JANE DOE")
    older = await collect(
        domain, site_for(domain, old_page), at=datetime.now(UTC) - timedelta(hours=8)
    )
    await people.apply(await people.lease(domain), older.batch, report=older.report)
    names = {
        row[0]
        for row in await people.rows(
            "SELECT display_name FROM sourcing.persons WHERE domain = :d", d=domain
        )
    }
    assert "Jane Doe" in names and "JANE DOE" not in names


async def test_an_ambiguous_page_persists_no_contact(people):
    domain = people.domain()
    html = page(
        grid(
            card("John Smith", "Software Engineer", extra=mailto(f"js@{domain}")),
            card("John Smith", "Account Executive"),
            card("Jane Doe", "CEO", extra=mailto(f"jane@{domain}")),
        )
    )
    result = await collect(domain, site_for(domain, html))
    await people.apply(await people.lease(domain), result.batch, report=result.report)
    counts = await people.counts(domain)
    assert counts["persons"] == 1 and counts["channels"] == 0


async def test_failed_collection_persists_only_its_attempt(people):
    domain = people.domain()
    s = Site()
    s.routes[f"https://{domain}/robots.txt"] = (
        Site().robots(status=503).routes["https://acme.test/robots.txt"]
    )
    result = await collect(domain, s)
    await people.apply(await people.lease(domain), result.batch, report=result.report)
    counts = await people.counts(domain)
    assert counts["attempts"] == 1 and counts["persons"] == counts["pages"] == 0


async def test_hints_load_the_registry_and_ignore_an_unusable_stored_discovery(people):
    domain = people.domain()
    result = await collect(domain, site_for(domain, team_for(domain)))
    await people.apply(await people.lease(domain), result.batch, report=result.report)
    async with people.engine.connect() as connection:
        await connection.execute(
            text(
                "INSERT INTO sourcing.research_runs (caller_service, request_id, domain, status, "
                "discovery_result, completed_at) "
                "VALUES ('inroad-api', :r, :d, 'completed', CAST(:p AS jsonb), now())"
            ),
            {"r": str(uuid.uuid4()), "d": domain, "p": '{"schema_version": 999}'},
        )
        await connection.commit()
    try:
        async with people.session() as db:
            hints = await load_hints(db, domain=domain, max_discovery_age=timedelta(days=7))
        assert hints.registry_urls == (f"https://{domain}/team",)
        assert hints.stored_root_url is None and hints.stored_urls == ()
    finally:
        async with people.engine.connect() as connection:
            await connection.execute(
                text("DELETE FROM sourcing.research_runs WHERE domain = :d"), {"d": domain}
            )
            await connection.commit()
