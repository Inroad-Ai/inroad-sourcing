"""Retention purge on real Postgres (DESIGN.md 8.3; D5 provisional): the
90-day ceiling, dependent cleanup, chunking, interrupted and repeated
runs, verification, and parity with the Stage 1 policy."""

from __future__ import annotations

import re

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.people_errors import PeopleDbErrorCode
from app.db.people_privacy import PeopleErasureError, purge, retention_overdue
from app.domain.people_retention import DEFAULT_RETENTION_POLICY
from tests.people_db_helpers import Card, Page, PeopleHarness

pytestmark = pytest.mark.asyncio

_OBSERVED_TABLES = (
    "persons",
    "person_affiliations",
    "person_roles",
    "contact_channels",
    "people_pages",
    "people_page_revisions",
)


@pytest.fixture
async def people(test_database_url):
    engine = create_async_engine(test_database_url)
    harness = PeopleHarness(engine)
    try:
        yield harness
    finally:
        await harness.cleanup()
        await engine.dispose()


async def age(people, domain: str, interval: str) -> None:
    """Move every observation of a domain into the past (guards off)."""
    scope = {
        "persons": "domain = :d",
        "person_affiliations": "person_id IN (SELECT id FROM sourcing.persons WHERE domain = :d)",
        "person_roles": "affiliation_id IN (SELECT a.id FROM sourcing.person_affiliations a "
        "JOIN sourcing.persons p ON p.id = a.person_id WHERE p.domain = :d)",
        "contact_channels": "domain = :d",
        "people_pages": "domain = :d",
        "people_page_revisions": (
            "page_id IN (SELECT id FROM sourcing.people_pages WHERE domain = :d)"
        ),
    }
    await people.backdate(
        f"UPDATE sourcing.people_page_observations SET observed_at = now() - interval '{interval}' "
        "WHERE revision_id IN (SELECT rv.id FROM sourcing.people_page_revisions rv "
        "JOIN sourcing.people_pages pg ON pg.id = rv.page_id WHERE pg.domain = :d)",
        d=domain,
    )
    for table in _OBSERVED_TABLES:
        await people.backdate(
            f"UPDATE sourcing.{table} SET first_observed_at = now() - interval '{interval}', "
            f"last_observed_at = now() - interval '{interval}' WHERE {scope[table]}",
            d=domain,
        )


async def purge_all(people, limit: int = 1000) -> int:
    total = 0
    for _ in range(100):
        async with people.session() as db:
            result = await purge(db, limit=limit)
            await db.commit()
        total += result.total
        if not result.more_remaining:
            return total
    raise AssertionError("purge did not converge")


async def test_rows_inside_the_ceiling_are_kept(people):
    domain = people.domain()
    await people.ingest(domain, [Card("Jane Doe", "CEO", emails=(f"jane@{domain}",))])
    await age(people, domain, "89 days 23 hours")
    await purge_all(people)
    counts = await people.counts(domain)
    assert (counts["persons"], counts["roles"], counts["channels"], counts["evidence"]) == (
        1,
        1,
        1,
        3,
    )
    assert (counts["revisions"], counts["pages"]) == (1, 1)


async def test_rows_past_the_ceiling_are_removed_with_every_dependent(people):
    domain = people.domain()
    await people.ingest(
        domain,
        [Card("Jane Doe", "CEO", emails=(f"jane@{domain}",)), Card("Ola Nordmann", "CTO")],
        company_emails=(f"press@{domain}",),
    )
    await people.ingest(domain, [Card("Jane Doe", "CEO")], pages=[Page(revision="r2")])  # absence
    await age(people, domain, "90 days 1 hour")
    await purge_all(people)
    counts = await people.counts(domain)
    assert {k: v for k, v in counts.items() if k != "attempts"} == {
        "persons": 0,
        "affiliations": 0,
        "roles": 0,
        "channels": 0,
        "evidence": 0,
        "absences": 0,
        "revisions": 0,
        "pages": 0,
    }
    assert all(value == 0 for value in (await _overdue(people)).values())


async def test_old_evidence_goes_while_a_live_target_keeps_fresh_evidence(people):
    domain = people.domain()
    await people.ingest(domain, [Card("Jane Doe", "CEO")])
    await people.backdate(
        "UPDATE sourcing.people_page_observations SET observed_at = now() - interval '100 days' "
        "WHERE revision_id IN (SELECT rv.id FROM sourcing.people_page_revisions rv "
        "JOIN sourcing.people_pages pg ON pg.id = rv.page_id WHERE pg.domain = :d)",
        d=domain,
    )
    await people.backdate(
        "UPDATE sourcing.people_page_revisions "
        "SET first_observed_at = now() - interval '100 days', "
        "last_observed_at = now() - interval '100 days' WHERE page_id IN "
        "(SELECT id FROM sourcing.people_pages WHERE domain = :d)",
        d=domain,
    )
    await people.ingest(domain, [Card("Jane Doe", "CEO")], pages=[Page(revision="r2")])
    await purge_all(people)
    counts = await people.counts(domain)
    assert counts["persons"] == 1 and counts["revisions"] == 1
    assert counts["evidence"] == 2  # affiliation + role, on the fresh revision only


async def test_a_role_ages_out_while_its_affiliation_stays(people):
    domain = people.domain()
    await people.ingest(domain, [Card("Jane Doe", "Engineer")])
    await people.backdate(
        "UPDATE sourcing.person_roles SET first_observed_at = now() - interval '100 days', "
        "last_observed_at = now() - interval '100 days' WHERE affiliation_id IN (SELECT a.id FROM "
        "sourcing.person_affiliations a JOIN sourcing.persons p ON p.id = a.person_id "
        "WHERE p.domain = :d)",
        d=domain,
    )
    await purge_all(people)
    counts = await people.counts(domain)
    assert counts["roles"] == 0 and counts["affiliations"] == 1 and counts["persons"] == 1


async def test_chunked_purge_converges_and_reruns_are_harmless(people):
    domain = people.domain()
    cards = [Card(f"Person Number{chr(65 + i)}", "Engineer") for i in range(7)]
    await people.ingest(domain, cards)
    await age(people, domain, "120 days")
    removed = await purge_all(people, limit=2)
    assert removed > 0
    assert (await people.counts(domain))["persons"] == 0
    async with people.session() as db:
        rerun = await purge(db, limit=2)
        await db.commit()
    assert not rerun.more_remaining


async def test_an_interrupted_purge_rolls_back_and_the_next_run_finishes(people):
    domain = people.domain()
    await people.ingest(domain, [Card("Jane Doe", "CEO")])
    await age(people, domain, "120 days")
    async with people.session() as db:
        result = await purge(db, limit=1000)
        assert result.total > 0
        await db.rollback()  # interrupted before commit
    assert (await people.counts(domain))["persons"] == 1
    await purge_all(people)
    assert (await people.counts(domain))["persons"] == 0


async def test_suppression_rows_are_never_purged(people):
    from app.db.people_privacy import ErasureIdentifier
    from tests.test_people_erasure import new_request, run_erasure

    request = new_request(people)
    await run_erasure(people, request, [ErasureIdentifier.email("kept@ledger.test")])
    await people.backdate(
        "UPDATE sourcing.people_suppressions SET created_at = now() - interval '5 years' "
        "WHERE erasure_request_id = :r",
        r=request,
    )
    await purge_all(people)
    assert (
        await people.scalar(
            "SELECT count(*) FROM sourcing.people_suppressions WHERE erasure_request_id = :r",
            r=request,
        )
        == 1
    )


async def test_operational_rows_follow_the_one_year_rule(people):
    domain = people.domain()
    await people.ingest(domain, [Card("Jane Doe", "CEO")])
    await age(people, domain, "120 days")
    await people.backdate(
        "UPDATE sourcing.people_provider_attempts SET recorded_at = now() - interval '366 days' "
        "WHERE domain = :d",
        d=domain,
    )
    await people.backdate(
        "UPDATE sourcing.people_runs SET created_at = now() - interval '366 days', "
        "status = 'completed', collection_status = 'ok' WHERE domain = :d",
        d=domain,
    )
    await people.backdate(
        "UPDATE sourcing.people_collection_states "
        "SET last_attempt_at = now() - interval '366 days', "
        "lease_expires_at = now() - interval '366 days' WHERE domain = :d",
        d=domain,
    )
    await purge_all(people)
    for table in ("people_provider_attempts", "people_runs", "people_collection_states"):
        assert (
            await people.scalar(
                f"SELECT count(*) FROM sourcing.{table} WHERE domain = :d", d=domain
            )
            == 0
        )


async def test_invalid_limits_are_refused(people):
    for limit in (0, -1, 10001):
        async with people.session() as db:
            with pytest.raises(PeopleErasureError) as refused:
                await purge(db, limit=limit)
        assert refused.value.code is PeopleDbErrorCode.INVALID_INPUT


async def test_sql_retention_values_match_the_stage_1_policy(test_database_url):
    engine = create_async_engine(test_database_url)
    try:
        async with engine.connect() as connection:
            for function in ("people_purge", "people_retention_overdue"):
                source = await connection.scalar(
                    text("SELECT prosrc FROM pg_proc WHERE proname = :f"), {"f": function}
                )
                days = {int(n) for n in re.findall(r"interval '(\d+) days'", source)}
                assert days == {
                    DEFAULT_RETENTION_POLICY.observation_retention.days,
                    DEFAULT_RETENTION_POLICY.operational_retention.days,
                }
    finally:
        await engine.dispose()


async def _overdue(people) -> dict[str, int]:
    async with people.session() as db:
        found = await retention_overdue(db)
    # Other tests' leftovers are not this test's concern; only this test's
    # domains are aged, so a non-zero class here would come from them.
    return {k: v for k, v in found.items() if k not in ("attempt", "collection_state", "run")}
