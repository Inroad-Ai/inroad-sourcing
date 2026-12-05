from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from app.core.settings import settings
from app.db import register_discoveries as register_db
from app.discovery import betalist
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.jobs import betalist_intake as job
from app.jobs.register_common import API_POLICY
from app.models.register_discovery import RegisterDiscovery
from app.net.fetcher import SafeFetcher
from app.services import betalist_intake as svc
from tests.mock_transport import StreamingMockTransport, streaming_response


def _row(slug: str, name: str, tagline: str) -> str:
    return (
        f'<div><a data-action="quick-look#open" class="x" href="/startups/{slug}">{name}</a></div>'
        f'<p class="line-clamp-2">{tagline}</p>'
        f'<form action="/startups/{slug}/follow"><span>Follow</span></form>'
    )


def _page(today=(), yesterday=(), boosted=()) -> bytes:
    def shelf(shelf_id: str, rows) -> str:
        return f'<section><h2 id="{shelf_id}">x</h2>{"".join(_row(*r) for r in rows)}</section>'

    return (
        "<html><body>"
        + shelf("shelf-boosted", boosted)
        + shelf("shelf-new-today", today)
        + shelf("shelf-popular-this-week", [("popular-one", "Popular", "old")])
        + shelf("shelf-yesterday", yesterday)
        + shelf("shelf-browse-by-category", [])
        + "</body></html>"
    ).encode()


TODAY = [("coinask", "Coinask", "An AI crypto assistant &amp; more"), ("demoly", "Demoly", "Demos")]
YESTERDAY = [("zypmi", "Zypmi", "Notes"), ("coinask", "Coinask", "dup")]


def test_only_the_new_shelves_are_read_once_each():
    page = _page(today=TODAY, yesterday=YESTERDAY, boosted=[("paid-one", "Paid", "ad")])
    got = betalist.parse_listing(page)
    assert [s.slug for s in got] == ["coinask", "demoly", "zypmi"]
    assert got[0].tagline == "An AI crypto assistant & more"


def test_a_page_without_the_shelves_is_a_parse_error():
    with pytest.raises(betalist.BetalistParseError):
        betalist.parse_listing(b"<html><h1>Maintenance</h1></html>")


def test_a_shelf_with_no_startups_is_empty_not_an_error():
    assert betalist.parse_listing(_page()) == []


def test_the_real_page_shape_parses():
    sample = Path(__file__).parent / "fixtures" / "betalist_home.html"
    got = betalist.parse_listing(sample.read_bytes())
    assert len(got) >= 3 and all(s.name and s.slug for s in got)


@pytest.mark.parametrize(
    ("location", "domain"),
    [
        ("https://coinask.ai/?ref=betalist&utm_source=betalist", "coinask.ai"),
        ("https://www.acme.io/x", "acme.io"),
        ("https://betalist.com/startups/gone", None),
        ("https://twitter.com/acme", None),
        ("not a url", None),
    ],
)
def test_domain_from_location(location, domain):
    assert svc.domain_from_location(location) == domain


class Site:
    """Fake betalist.com. `visits` maps slug -> Location, or a status code."""

    def __init__(self, home: bytes, visits: dict[str, object], home_status: int = 200):
        self.home, self.visits, self.home_status = home, visits, home_status
        self.requests: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        assert request.url.host == "betalist.com"
        if request.url.path == "/":
            return streaming_response(
                self.home_status, content=self.home, headers={"content-type": "text/html"}
            )
        slug = request.url.path.split("/")[2]
        result = self.visits[slug]
        if isinstance(result, int):
            return streaming_response(result, content=b"x", headers={"content-type": "text/html"})
        return streaming_response(301, headers={"location": result})


async def _run(site: Site, known=frozenset()):
    stored: list[RegisterEntry] = []

    async def store(entries):
        stored.extend(entries)
        return len(entries)

    async def known_fn(slugs):
        return {s for s in slugs if s in known}

    delays: list[float] = []

    async def sleep(seconds):
        delays.append(seconds)

    fetcher = SafeFetcher(API_POLICY, transport=StreamingMockTransport(site.handler))
    try:
        outcome = await svc.run(
            fetcher=fetcher, policy=API_POLICY, store=store, known=known_fn, sleep=sleep
        )
    finally:
        await fetcher.aclose()
    return outcome, stored, delays


async def test_leads_get_the_domain_from_the_visit_redirect():
    site = Site(
        _page(today=TODAY),
        {"coinask": "https://coinask.ai/?ref=betalist", "demoly": "https://demoly.app/"},
    )
    outcome, stored, delays = await _run(site)
    assert [(e.external_id, e.domain, e.source) for e in stored] == [
        ("coinask", "coinask.ai", "betalist"),
        ("demoly", "demoly.app", "betalist"),
    ]
    assert stored[0].company_name == "Coinask" and stored[0].country == "unknown"
    assert (outcome.found, outcome.stored, outcome.failed, outcome.requests) == (2, 2, 0, 3)
    assert delays == [svc.VISIT_DELAY_SECONDS] * 2


async def test_the_startup_site_is_never_requested():
    site = Site(_page(today=TODAY), {"coinask": "https://coinask.ai/", "demoly": "https://d.io/"})
    await _run(site)
    assert all("betalist.com" in url for url in site.requests)


async def test_known_startups_are_not_visited_again():
    site = Site(_page(today=TODAY), {"demoly": "https://demoly.app/"})
    outcome, stored, _ = await _run(site, known=frozenset({"coinask"}))
    assert [e.external_id for e in stored] == ["demoly"]
    assert not any("coinask" in url for url in site.requests)
    assert outcome.requests == 2


async def test_a_non_company_target_stores_the_lead_without_a_domain():
    site = Site(_page(today=TODAY[:1]), {"coinask": "https://twitter.com/coinask"})
    _, stored, _ = await _run(site)
    assert stored[0].domain is None


async def test_a_failed_visit_is_skipped_and_retried_on_a_later_run():
    site = Site(_page(today=TODAY), {"coinask": 500, "demoly": "https://demoly.app/"})
    outcome, stored, _ = await _run(site)
    assert [e.external_id for e in stored] == ["demoly"]
    assert outcome.failed == 1


async def test_a_visit_that_is_a_page_not_a_redirect_stores_nothing():
    site = Site(_page(today=TODAY[:1]), {"coinask": 200})
    outcome, stored, _ = await _run(site)
    assert stored == [] and outcome.failed == 1


async def test_a_listing_error_stores_nothing():
    outcome, stored, _ = await _run(Site(_page(today=TODAY), {}, home_status=503))
    assert stored == [] and outcome.failed == 1 and outcome.requests == 1


async def test_a_layout_change_stores_nothing_and_visits_nothing():
    site = Site(b"<html>new design</html>", {})
    outcome, stored, _ = await _run(site)
    assert stored == [] and outcome.failed == 1 and len(site.requests) == 1


async def test_visits_are_capped():
    rows = [(f"s{i}", f"S{i}", "t") for i in range(svc.MAX_VISITS + 10)]
    site = Site(_page(today=rows), {f"s{i}": "https://a.io/" for i in range(len(rows))})
    outcome, _, _ = await _run(site)
    assert outcome.found == svc.MAX_VISITS


async def test_existing_ids_lookup_and_conflict_skip(db_session):
    entry = RegisterEntry(
        source=RegisterSource.BETALIST,
        external_id="coinask",
        company_name="Coinask",
        country="unknown",
    )
    assert await register_db.insert_batch(db_session, [entry]) == 1
    assert await register_db.insert_batch(db_session, [entry]) == 0
    got = await register_db.existing_external_ids(db_session, "betalist", ["coinask", "other"])
    assert got == {"coinask"}
    assert await register_db.existing_external_ids(db_session, "betalist", []) == set()
    rows = (await db_session.scalars(select(RegisterDiscovery))).all()
    assert [r.source for r in rows] == ["betalist"]


async def test_the_job_does_nothing_while_disabled(monkeypatch):
    monkeypatch.setattr(settings, "betalist_intake_enabled", False)

    def boom(*a, **k):
        raise AssertionError("must not fetch")

    monkeypatch.setattr(job, "SafeFetcher", boom)
    await job.betalist_intake_job({})


def test_the_cron_runs_daily_one_at_a_time():
    cron = job.cron_job()
    assert cron.unique is True and cron.job_id == job.JOB_ID
    assert cron.hour == {5} and cron.minute == {0}
