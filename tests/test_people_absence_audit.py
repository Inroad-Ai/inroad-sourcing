"""G4 closure audit of absence observations (DESIGN.md section 22).

The question: does each end of an absent revision's observation window
correspond to a distinct, successfully completed, confident page
observation? These tests show which writes move the window, and that
non-qualifying observations (truncated, ambiguous) move it too - so the
window cannot prove independent qualifying scans, and absence transitions
are withheld until a schema change records qualifying observations.

All names are invented; no live network."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.people_ingest import PeopleApplyStatus, _listing_statuses
from app.domain.people import ListingStatus
from app.domain.people_budget import PeopleBudget
from app.domain.people_keys import name_key
from app.domain.people_policy import DEFAULT_PEOPLE_POLICY
from app.people.extract import ExtractionLimits
from app.services.first_party_people import FirstPartyPeopleProvider
from tests.first_party_site import Site
from tests.mock_transport import streaming_response
from tests.people_corpus import card, grid, page
from tests.people_db_helpers import PeopleHarness

pytestmark = pytest.mark.asyncio

FILLER = "<p>" + "We build careful software. " * 400 + "</p>"
THREE = page(grid(card("Jane Doe", "CEO"), card("Ola Nordmann", "CTO"), card("Kim Lee", "CFO")))
TWO = page(grid(card("Jane Doe", "CEO"), card("Ola Nordmann", "CTO")) + FILLER)
NOW = datetime.now(UTC)


@pytest.fixture
async def people(test_database_url):
    engine = create_async_engine(test_database_url)
    harness = PeopleHarness(engine)
    try:
        yield harness
    finally:
        await harness.cleanup()
        await engine.dispose()


def site(domain: str, team: str, *, extra: dict[str, str] | None = None) -> Site:
    root = f"https://{domain}"
    s = Site()
    s.routes[f"{root}/robots.txt"] = lambda _r: streaming_response(
        200, content=b"User-agent: *\nAllow: /\n", headers={"content-type": "text/plain"}
    )
    links = '<a href="/team">Our Team</a>' + "".join(
        f'<a href="/{path}">{path.title()}</a>' for path in (extra or {})
    )
    s.html(f"{root}/", page(links)).html(f"{root}/team", team)
    for path, body in (extra or {}).items():
        s.html(f"{root}/{path}", body)
    return s


async def scan(people, domain, team, *, at, extraction=None, extra=None, release=True):
    """One attempt through the real provider, attested as it fetches (D21)."""
    lease = await people.lease(domain)
    attestor = people.attestor(lease)
    provider = FirstPartyPeopleProvider(
        transport=site(domain, team, extra=extra).transport(),
        clock=lambda: at,
        **({"extraction": extraction} if extraction else {}),
    )
    result = await provider.collect(
        domain=domain, budget=PeopleBudget(DEFAULT_PEOPLE_POLICY), attestor=attestor
    )
    applied = await people.apply(
        lease, result.batch, report=result.report, release=release, attestor=attestor
    )
    return result, applied, lease


async def kim(people, domain) -> ListingStatus:
    async with people.session() as db:
        return (await _listing_statuses(db, domain, [name_key("Kim Lee")]))[name_key("Kim Lee")]


async def team_revisions(people, domain):
    return await people.rows(
        "SELECT rv.revision_hash, rv.complete, rv.first_observed_at, rv.last_observed_at "
        "FROM sourcing.people_page_revisions rv "
        "JOIN sourcing.people_pages pg ON pg.id = rv.page_id "
        "WHERE pg.domain = :d AND pg.normalized_url LIKE '%/team' ORDER BY rv.first_observed_at",
        d=domain,
    )


# --- which writes move a revision's window -------------------------------------------


async def test_an_idempotent_replay_does_not_move_the_window(people):
    domain = people.domain()
    result, _, lease = await scan(people, domain, TWO, at=NOW, release=False)
    before = await team_revisions(people, domain)
    again = await people.apply(lease, result.batch, report=result.report, attest=False)
    assert again.status is PeopleApplyStatus.ALREADY_APPLIED
    assert await team_revisions(people, domain) == before


async def test_a_failed_retry_does_not_move_the_window(people):
    domain = people.domain()
    await scan(people, domain, TWO, at=NOW - timedelta(hours=2))
    before = await team_revisions(people, domain)
    failing = Site()
    failing.routes[f"https://{domain}/robots.txt"] = lambda _r: streaming_response(503)
    provider = FirstPartyPeopleProvider(transport=failing.transport())
    result = await provider.collect(domain=domain, budget=PeopleBudget(DEFAULT_PEOPLE_POLICY))
    await people.apply(await people.lease(domain), result.batch, report=result.report)
    assert await team_revisions(people, domain) == before


async def test_a_truncated_scan_with_the_same_payload_moves_the_window(people):
    """The decisive case: a non-qualifying observation widens the window of
    a revision that is already marked complete."""
    domain = people.domain()
    await scan(people, domain, TWO, at=NOW - timedelta(hours=30))
    result, _, _ = await scan(
        people,
        domain,
        TWO,
        at=NOW,
        extraction=ExtractionLimits(max_html_chars=len(TWO) - 500),  # cuts the filler only
    )
    assert result.report.stats.pages_truncated == 1 and not result.batch.pages[0].complete
    ((_, complete, first, last),) = await team_revisions(people, domain)
    assert complete and last - first >= timedelta(hours=24)  # one qualifying scan, wide window


async def test_an_ambiguous_scan_with_the_same_payload_moves_the_window(people):
    domain = people.domain()
    await scan(people, domain, TWO, at=NOW - timedelta(hours=30))
    conflicting = page(grid(card("Jane Doe", "Software Engineer"), card("Mei Chen", "COO")))
    result, _, _ = await scan(people, domain, TWO, at=NOW, extra={"about": conflicting})
    team = next(p for p in result.batch.pages if p.normalized_url.endswith("/team"))
    assert not team.complete  # ambiguous this run (Jane conflicts across pages)
    ((_, complete, first, last),) = await team_revisions(people, domain)
    assert complete and last - first >= timedelta(hours=24)


async def test_an_older_observation_arriving_late_moves_the_window_start(people):
    domain = people.domain()
    await scan(people, domain, TWO, at=NOW)
    await scan(people, domain, TWO, at=NOW - timedelta(hours=40))
    ((_, _, first, last),) = await team_revisions(people, domain)
    assert last - first >= timedelta(hours=39)


# --- no transition is inferred from the window -----------------------------------------


async def test_one_qualifying_scan_plus_a_truncated_one_is_not_a_departure(people):
    domain = people.domain()
    await scan(people, domain, THREE, at=NOW - timedelta(hours=72))
    _, applied, _ = await scan(people, domain, TWO, at=NOW - timedelta(hours=48))
    assert applied.absences_recorded == 1
    await scan(
        people, domain, TWO, at=NOW, extraction=ExtractionLimits(max_html_chars=len(TWO) - 500)
    )
    assert await kim(people, domain) is not ListingStatus.NO_LONGER_LISTED


@pytest.mark.parametrize(
    ("gap", "expected"),
    [
        (timedelta(hours=5), ListingStatus.LISTED),
        (timedelta(hours=30), ListingStatus.NO_LONGER_LISTED),
    ],
)
async def test_independent_qualifying_scans_follow_the_24_hour_rule(people, gap, expected):
    """D20: two independent qualifying scans of an unchanged page."""
    domain = people.domain()
    await scan(people, domain, THREE, at=NOW - gap - timedelta(hours=24))
    await scan(people, domain, TWO, at=NOW - gap)
    await scan(people, domain, TWO, at=NOW)  # unchanged page contents
    assert await kim(people, domain) is expected


async def test_a_layout_change_records_nothing_and_never_transitions(people):
    domain = people.domain()
    await scan(people, domain, THREE, at=NOW - timedelta(hours=48))
    _, applied, _ = await scan(
        people, domain, page("<p>Our team page is moving.</p>"), at=NOW - timedelta(hours=24)
    )
    assert applied.absences_recorded == 0
    assert await kim(people, domain) is ListingStatus.LISTED


async def test_a_revision_is_only_written_by_a_batch_that_observed_it(people):
    """There is no write path for a revision other than apply_people_batch
    with a provider batch: a run that did not fetch the page leaves it alone."""
    domain = people.domain()
    await scan(people, domain, TWO, at=NOW - timedelta(hours=3))
    before = await team_revisions(people, domain)
    elsewhere = page(grid(card("Kim Lee", "CFO"), card("Mei Chen", "COO")))
    s = site(domain, TWO)
    s.html(f"https://{domain}/", page('<a href="/leadership">Leadership</a>'))
    s.html(f"https://{domain}/leadership", elsewhere)
    provider = FirstPartyPeopleProvider(transport=s.transport())
    result = await provider.collect(domain=domain, budget=PeopleBudget(DEFAULT_PEOPLE_POLICY))
    await people.apply(await people.lease(domain), result.batch, report=result.report)
    assert await team_revisions(people, domain) == before
