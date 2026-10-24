"""D20 (Stage 4.5): independent, qualifying page observations, and listing
status derived from them (DESIGN.md section 23). Real Postgres, scripted
sites, invented names, no live network."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.db import people_lease as lease_db
from app.db.people_ingest import PeopleApplyStatus, _listing_statuses
from app.db.people_privacy import ErasureIdentifier, erase, purge, register_erasure
from app.domain.people import ListingStatus
from app.domain.people_budget import PeopleBudget
from app.domain.people_keys import name_key
from app.domain.people_policy import DEFAULT_PEOPLE_POLICY
from app.people.extract import ExtractionLimits
from app.services.first_party_people import FirstPartyPeopleProvider
from tests.people_corpus import card, grid, page
from tests.people_db_helpers import PeopleHarness
from tests.test_people_absence_audit import FILLER, site

pytestmark = pytest.mark.asyncio

NOW = datetime.now(UTC)
THREE = page(grid(card("Jane Doe", "CEO"), card("Ola Nordmann", "CTO"), card("Kim Lee", "CFO")))
TWO = page(grid(card("Jane Doe", "CEO"), card("Ola Nordmann", "CTO")) + FILLER)
KIM = name_key("Kim Lee")


@pytest.fixture
async def people(test_database_url):
    engine = create_async_engine(test_database_url)
    harness = PeopleHarness(engine)
    try:
        yield harness
    finally:
        await harness.cleanup()
        await engine.dispose()


async def collect(domain, team, *, at, attestor=None, extraction=None, extra=None, routes=None):
    """The real provider; with `attestor`, it attests what it fetched (D21)."""
    s = site(domain, team, extra=extra)
    for url, responder in (routes or {}).items():
        s.routes[url] = responder
    provider = FirstPartyPeopleProvider(
        transport=s.transport(),
        clock=lambda: at,
        **({"extraction": extraction} if extraction else {}),
    )
    return await provider.collect(
        domain=domain, budget=PeopleBudget(DEFAULT_PEOPLE_POLICY), attestor=attestor
    )


async def attempt(people, domain, **kwargs):
    """A claimed run, its lease and its attestor, as orchestration opens them."""
    lease = await people.lease(domain, **kwargs)
    return lease, people.attestor(lease)


async def scan(people, domain, team, *, at, **kwargs):
    lease, attestor = await attempt(people, domain)
    result = await collect(domain, team, at=at, attestor=attestor, **kwargs)
    applied = await people.apply(lease, result.batch, report=result.report, attestor=attestor)
    return result, applied


async def observations(people, domain) -> int:
    return int(
        await people.scalar(
            "SELECT count(*) FROM sourcing.people_page_observations o "
            "JOIN sourcing.people_page_revisions rv ON rv.id = o.revision_id "
            "JOIN sourcing.people_pages pg ON pg.id = rv.page_id WHERE pg.domain = :d",
            d=domain,
        )
    )


async def kim(people, domain) -> ListingStatus:
    async with people.session() as db:
        return (await _listing_statuses(db, domain, [KIM]))[KIM]


TRUNCATING = ExtractionLimits(max_html_chars=len(TWO) - 500)


# --- what counts as a qualifying observation -------------------------------------------


async def test_one_confident_scan_plus_an_idempotent_replay_is_one_observation(people):
    domain = people.domain()
    lease, attestor = await attempt(people, domain)
    result = await collect(domain, TWO, at=NOW, attestor=attestor)
    await people.apply(lease, result.batch, report=result.report, release=False, attestor=attestor)
    again = await people.apply(lease, result.batch, report=result.report, attestor=attestor)
    assert again.status is PeopleApplyStatus.ALREADY_APPLIED
    assert await observations(people, domain) == 1


async def test_truncated_and_ambiguous_scans_record_no_observation(people):
    domain = people.domain()
    _, first = await scan(people, domain, TWO, at=NOW - timedelta(hours=30))
    _, truncated = await scan(
        people, domain, TWO, at=NOW - timedelta(hours=20), extraction=TRUNCATING
    )
    conflicting = page(grid(card("Jane Doe", "Software Engineer"), card("Mei Chen", "COO")))
    _, ambiguous = await scan(people, domain, TWO, at=NOW, extra={"about": conflicting})
    assert first.page_observations_recorded == 1
    assert truncated.page_observations_recorded == 0
    # Both pages hold the ambiguous name (Jane, conflicting functions): neither counts.
    assert ambiguous.page_observations_recorded == 0
    assert await observations(people, domain) == 1
    team_rows = await people.scalar(
        "SELECT count(*) FROM sourcing.people_page_observations o "
        "JOIN sourcing.people_page_revisions rv ON rv.id = o.revision_id "
        "JOIN sourcing.people_pages pg ON pg.id = rv.page_id "
        "WHERE pg.domain = :d AND pg.normalized_url LIKE '%/team'",
        d=domain,
    )
    assert team_rows == 1  # only the confident scan of /team


async def test_a_failed_retry_records_nothing(people):
    domain = people.domain()
    from tests.mock_transport import streaming_response

    lease, attestor = await attempt(people, domain)
    result = await collect(
        domain,
        TWO,
        at=NOW,
        attestor=attestor,
        routes={f"https://{domain}/robots.txt": lambda _r: streaming_response(503)},
    )
    applied = await people.apply(lease, result.batch, report=result.report, attestor=attestor)
    assert applied.page_observations_recorded == 0 and await observations(people, domain) == 0


async def test_a_partial_run_records_only_its_confident_pages(people):
    from tests.mock_transport import streaming_response

    domain = people.domain()
    lease, attestor = await attempt(people, domain)
    result = await collect(
        domain,
        TWO,
        at=NOW,
        attestor=attestor,
        extra={"leadership": THREE},
        routes={f"https://{domain}/leadership": lambda _r: streaming_response(500)},
    )
    assert result.report.outcome.value == "partial"
    applied = await people.apply(lease, result.batch, report=result.report, attestor=attestor)
    assert applied.page_observations_recorded == 1  # /team, fully read and confident


async def test_the_same_revision_in_independent_runs_is_two_observations(people):
    domain = people.domain()
    await scan(people, domain, TWO, at=NOW - timedelta(hours=2))
    await scan(people, domain, TWO, at=NOW)
    assert await observations(people, domain) == 2
    revisions = await people.scalar(
        "SELECT count(DISTINCT o.revision_id) FROM sourcing.people_page_observations o "
        "JOIN sourcing.people_page_revisions rv ON rv.id = o.revision_id "
        "JOIN sourcing.people_pages pg ON pg.id = rv.page_id WHERE pg.domain = :d",
        d=domain,
    )
    assert revisions == 1


async def test_a_batch_replayed_without_a_fresh_fetch_is_not_a_new_observation(people):
    domain = people.domain()
    first_lease, first = await attempt(people, domain)
    result = await collect(domain, TWO, at=NOW - timedelta(hours=26), attestor=first)
    await people.apply(first_lease, result.batch, report=result.report, attestor=first)
    # The same output, applied again under a later lease (a recovered attempt
    # reusing cached output): its attestations are the first attempt's.
    for attestor in ("later", "first", None):
        later = await people.lease(domain)
        reused = await people.apply(
            later,
            result.batch,
            report=result.report,
            attestor={"later": people.attestor(later), "first": first, None: None}[attestor],
            attest=False,
        )
        assert reused.status is PeopleApplyStatus.APPLIED
        assert reused.page_observations_recorded == 0
    assert await observations(people, domain) == 1


async def test_a_stale_worker_records_no_observation(people):
    domain = people.domain()
    import asyncio

    stale, attestor = await attempt(people, domain, duration=timedelta(milliseconds=1))
    result = await collect(domain, TWO, at=NOW, attestor=attestor)
    await asyncio.sleep(0.05)
    await people.lease(domain)  # takeover
    with pytest.raises(lease_db.PeopleLeaseLostError):
        await people.apply(stale, result.batch, report=result.report, attestor=attestor)
    assert await observations(people, domain) == 0


# --- listing status ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("gap", "expected"),
    [
        (timedelta(hours=23), ListingStatus.LISTED),
        (timedelta(hours=24, minutes=5), ListingStatus.NO_LONGER_LISTED),
    ],
)
async def test_two_qualifying_omissions_need_24_hours(people, gap, expected):
    domain = people.domain()
    await scan(people, domain, THREE, at=NOW - gap - timedelta(hours=10))
    await scan(people, domain, TWO, at=NOW - gap)
    await scan(people, domain, TWO, at=NOW)
    assert await kim(people, domain) is expected


async def test_one_qualifying_and_one_truncated_omission_is_not_a_departure(people):
    domain = people.domain()
    await scan(people, domain, THREE, at=NOW - timedelta(hours=72))
    await scan(people, domain, TWO, at=NOW - timedelta(hours=48))
    await scan(people, domain, TWO, at=NOW, extraction=TRUNCATING)
    assert await kim(people, domain) is ListingStatus.LISTED


async def test_an_extractor_version_change_is_not_comparable(people):
    domain = people.domain()
    await scan(people, domain, THREE, at=NOW - timedelta(hours=72))
    await scan(people, domain, TWO, at=NOW - timedelta(hours=48))
    result = await collect(domain, TWO, at=NOW)
    # A v2 extractor's genuine scan (attested by the harness as v2).
    pages = tuple(replace(p, extractor_version="v2") for p in result.batch.pages)
    applied = await people.apply(
        await people.lease(domain), replace(result.batch, pages=pages), report=result.report
    )
    assert applied.page_observations_recorded == 1
    assert await kim(people, domain) is ListingStatus.LISTED  # the v2 scan does not count


async def test_a_layout_change_records_no_observation_and_no_departure(people):
    domain = people.domain()
    await scan(people, domain, THREE, at=NOW - timedelta(hours=72))
    for hours in (48, 0):
        _, applied = await scan(
            people, domain, page("<p>Being redesigned.</p>"), at=NOW - timedelta(hours=hours)
        )
        assert applied.page_observations_recorded == 0
    assert await kim(people, domain) is ListingStatus.LISTED


async def test_a_mass_disappearance_never_retires_anyone(people):
    domain = people.domain()
    many = page(grid(*(card(f"Person Number{chr(65 + i)}", "Engineer") for i in range(6))))
    few = page(grid(card("Person NumberA", "Engineer"), card("Person NumberB", "Engineer")))
    await scan(people, domain, many, at=NOW - timedelta(hours=72))
    for hours in (48, 0):
        _, applied = await scan(people, domain, few, at=NOW - timedelta(hours=hours))
        assert applied.absences_withheld == 1 and applied.page_observations_recorded == 1
    key = name_key("Person NumberF")
    async with people.session() as db:
        assert (await _listing_statuses(db, domain, [key]))[key] is ListingStatus.LISTED


async def test_late_arriving_older_omissions_do_not_count(people):
    domain = people.domain()
    await scan(people, domain, THREE, at=NOW)  # Kim seen now
    await scan(people, domain, TWO, at=NOW - timedelta(hours=60))  # older scans, applied late
    await scan(people, domain, TWO, at=NOW - timedelta(hours=30))
    assert await kim(people, domain) is ListingStatus.LISTED


async def test_purging_the_observations_reverts_the_transition(people):
    domain = people.domain()
    await scan(people, domain, THREE, at=NOW - timedelta(hours=60))
    await scan(people, domain, TWO, at=NOW - timedelta(hours=30))
    await scan(people, domain, TWO, at=NOW)
    assert await kim(people, domain) is ListingStatus.NO_LONGER_LISTED
    await people.backdate(
        "UPDATE sourcing.people_page_observations SET observed_at = now() - interval '91 days' "
        "WHERE revision_id IN (SELECT rv.id FROM sourcing.people_page_revisions rv "
        "JOIN sourcing.people_pages pg ON pg.id = rv.page_id WHERE pg.domain = :d)",
        d=domain,
    )
    for _ in range(20):
        async with people.session() as db:
            result = await purge(db, limit=1000)
            await db.commit()
        if not result.more_remaining:
            break
    assert await observations(people, domain) == 0
    assert await kim(people, domain) is ListingStatus.LISTED  # no stale transition


# --- erasure ---------------------------------------------------------------------------------


async def _erase(people, identifier):
    request = uuid.uuid4()
    people.requests.append(request)
    async with people.session() as db:
        await register_erasure(db, request_id=request, request_ref=f"T-{request.hex[:6]}")
        result = await erase(
            db,
            request_id=request,
            identifiers=[identifier],
            keyring=__import__("tests.people_db_helpers", fromlist=["RING"]).RING,
        )
        await db.commit()
    return result


async def test_erasure_removes_observation_evidence_of_removed_revisions_only(people):
    own_page = page(grid(card("Kim Lee", "CFO"), card("Mei Chen", "COO")))
    domain, other = people.domain(), people.domain()
    for d in (domain, other):
        await scan(people, d, THREE, at=NOW, extra={"leadership": own_page})
    before_other = await observations(people, other)
    await _erase(people, ErasureIdentifier.domain(domain))
    assert await observations(people, domain) == 0
    assert await observations(people, other) == before_other  # unrelated company untouched
    orphans = await people.scalar(
        "SELECT count(*) FROM sourcing.people_page_observations o "
        "LEFT JOIN sourcing.people_page_revisions rv ON rv.id = o.revision_id WHERE rv.id IS NULL"
    )
    assert orphans == 0


async def test_person_erasure_keeps_observations_other_people_still_need(people):
    domain = people.domain()
    await scan(people, domain, THREE, at=NOW)
    before = await observations(people, domain)
    await _erase(people, ErasureIdentifier.person(domain, "Kim Lee"))
    assert await observations(people, domain) == before  # the page still evidences Jane and Ola


async def test_suppression_between_collection_and_persistence_still_records_the_scan(people):
    domain = people.domain()
    lease, attestor = await attempt(people, domain)
    result = await collect(domain, THREE, at=NOW, attestor=attestor)
    await _erase(people, ErasureIdentifier.person(domain, "Kim Lee"))
    applied = await people.apply(lease, result.batch, report=result.report, attestor=attestor)
    assert applied.people_suppressed == 1 and applied.page_observations_recorded == 1
    assert await kim(people, domain) is ListingStatus.UNKNOWN  # never written, never sighted


async def test_overdue_reports_aged_observations_until_purged(people):
    from app.db.people_privacy import retention_overdue

    domain = people.domain()
    await scan(people, domain, TWO, at=NOW)
    async with people.session() as db:
        baseline = (await retention_overdue(db))["page_observation"]
    await people.backdate(
        "UPDATE sourcing.people_page_observations SET observed_at = now() - interval '91 days' "
        "WHERE revision_id IN (SELECT rv.id FROM sourcing.people_page_revisions rv "
        "JOIN sourcing.people_pages pg ON pg.id = rv.page_id WHERE pg.domain = :d)",
        d=domain,
    )
    async with people.session() as db:
        assert (await retention_overdue(db))["page_observation"] == baseline + 1
        await purge(db, limit=1000)
        await db.commit()
    async with people.session() as db:
        assert (await retention_overdue(db))["page_observation"] == 0


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE sourcing.people_page_observations SET extractor_version = 'forged'",
        "UPDATE sourcing.people_page_observations "
        "SET observed_at = observed_at - interval '2 days'",
        "UPDATE sourcing.people_page_observations SET lease_epoch = lease_epoch + 1",
        "TRUNCATE sourcing.people_page_observations",
    ],
)
async def test_observations_are_append_only_even_for_the_owner(people, statement):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    domain = people.domain()
    await scan(people, domain, TWO, at=NOW)
    with pytest.raises(DBAPIError) as refused:
        async with people.engine.connect() as connection:
            await connection.execute(
                text(
                    statement
                    + (
                        ""
                        if statement.startswith("TRUNCATE")
                        else " WHERE revision_id IN (SELECT rv.id FROM "
                        "sourcing.people_page_revisions rv JOIN sourcing.people_pages pg "
                        "ON pg.id = rv.page_id WHERE pg.domain = :d)"
                    )
                ),
                {"d": domain},
            )
    assert refused.value.orig.sqlstate == "55000"


async def _age_observations(people, domain, interval="91 days"):
    await people.backdate(
        f"UPDATE sourcing.people_page_observations SET observed_at = now() - interval '{interval}' "
        "WHERE revision_id IN (SELECT rv.id FROM sourcing.people_page_revisions rv "
        "JOIN sourcing.people_pages pg ON pg.id = rv.page_id WHERE pg.domain = :d)",
        d=domain,
    )


async def _overdue_observations(people) -> int:
    from app.db.people_privacy import retention_overdue

    async with people.session() as db:
        return (await retention_overdue(db))["page_observation"]


async def test_an_interrupted_purge_leaves_a_detectable_overdue_count(people):
    domain = people.domain()
    await scan(people, domain, THREE, at=NOW - timedelta(hours=60))
    await scan(people, domain, TWO, at=NOW - timedelta(hours=30))
    await scan(people, domain, TWO, at=NOW)
    assert await kim(people, domain) is ListingStatus.NO_LONGER_LISTED
    await _age_observations(people, domain)
    snapshot = "SELECT id, observed_at FROM sourcing.people_page_observations ORDER BY id"
    before = await people.rows(snapshot)
    async with people.session() as db:
        await purge(db, limit=1000)
        # PurgeResult has no observation count (DESIGN.md 24.4); look in-transaction.
        remaining = await db.scalar(
            text(
                "SELECT count(*) FROM sourcing.people_page_observations o "
                "JOIN sourcing.people_page_revisions rv ON rv.id = o.revision_id "
                "JOIN sourcing.people_pages pg ON pg.id = rv.page_id WHERE pg.domain = :d"
            ),
            {"d": domain},
        )
        assert remaining == 0
        await db.rollback()  # interrupted before commit
    assert await _overdue_observations(people) >= 3  # still owed, and visible
    assert await people.rows(snapshot) == before  # evidence exactly as it was


async def test_an_incomplete_purge_reports_work_remaining_until_complete(people):
    domain = people.domain()
    await scan(people, domain, TWO, at=NOW - timedelta(hours=2))
    await scan(people, domain, TWO, at=NOW)
    await _age_observations(people, domain)
    async with people.session() as db:
        first = await purge(db, limit=1)
        await db.commit()
    assert first.more_remaining and await _overdue_observations(people) >= 1
    for _ in range(10):
        async with people.session() as db:
            result = await purge(db, limit=1)
            await db.commit()
        if not result.more_remaining:
            break
    assert not result.more_remaining
    assert await _overdue_observations(people) == 0 and await observations(people, domain) == 0
