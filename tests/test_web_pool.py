"""The shared pool: pages we read are kept for a week, findings only when their
quote is on a page we read, and companies found anywhere join the company data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.models.register_discovery import RegisterDiscovery
from app.models.web_page import WebPage
from app.services import web_pages, web_pool
from app.services.own_pages import OwnPage


class _Own:
    def __init__(self, html: str | None, outcome: str = "read") -> None:
        self.html, self.outcome, self.reads = html, outcome, 0

    async def read(self, url: str) -> OwnPage:
        self.reads += 1
        return OwnPage(url, self.html, self.outcome)  # type: ignore[arg-type]


class _Rendered:
    def __init__(self, markdown: str | None) -> None:
        self.markdown, self.reads = markdown, 0

    async def read(self, url: str) -> str | None:
        self.reads += 1
        return self.markdown


PAGE = (
    "<html><head><title>Volt Grid</title></head><body><h1>Volt Grid</h1>"
    "<p>Volt Grid builds batteries for data centres and is hiring engineers in Berlin, "
    "with new sites opening across Germany this year and next.</p></body></html>"
)


async def test_a_page_read_is_kept_and_served_from_the_pool_for_a_week(db_session):
    own = _Own(PAGE)

    first = await web_pages.read(db_session, "https://voltgrid.example/", own=own, rendered=None)
    again = await web_pages.read(db_session, "https://voltgrid.example/", own=own, rendered=None)

    assert first.title == "Volt Grid" and "batteries" in first.text
    assert again.text == first.text and again.cached and own.reads == 1

    await db_session.execute(update(WebPage).values(read_at=datetime.now(UTC) - timedelta(days=8)))
    stale = await web_pages.read(db_session, "https://voltgrid.example/", own=own, rendered=None)
    assert not stale.cached and own.reads == 2


async def test_a_page_that_needs_a_browser_is_rendered_and_a_refusal_is_not(db_session):
    rendered = _Rendered("# Volt\n\nVolt Grid builds batteries and is hiring in Berlin now.")
    thin = _Own("<html><body><div id=app></div></body></html>")
    refused = _Own(None, "refused")

    page = await web_pages.read(db_session, "https://a.example/", own=thin, rendered=rendered)
    no = await web_pages.read(db_session, "https://b.example/", own=refused, rendered=rendered)

    assert "batteries" in page.text and rendered.reads == 1
    assert no.text == "" and no.outcome == "refused" and rendered.reads == 1


def _finding(**changes):
    values = {
        "kind": "company",
        "name": "Volt Grid",
        "domain": "voltgrid.example",
        "quote": "builds batteries for data centres",
        "url": "https://voltgrid.example/",
        "country": None,
    }
    return {**values, **changes}


async def test_findings_need_their_quote_on_a_page_we_read(db_session):
    await web_pages.read(db_session, "https://voltgrid.example/", own=_Own(PAGE), rendered=None)

    saved = await web_pool.save_findings(
        db_session,
        [
            _finding(),
            _finding(name="Made Up", domain="madeup.example", quote="they make rockets"),
            _finding(url="https://never-read.example/"),
        ],
    )

    assert (saved.accepted, saved.rejected) == (1, 2)


async def test_a_company_found_joins_the_company_data_once(db_session):
    await web_pages.read(db_session, "https://voltgrid.example/", own=_Own(PAGE), rendered=None)

    await web_pool.save_findings(db_session, [_finding(), _finding()])

    rows = (
        await db_session.scalars(
            select(RegisterDiscovery).where(RegisterDiscovery.domain == "voltgrid.example")
        )
    ).all()
    assert [(r.source, r.country) for r in rows] == [("agent_web", "unknown")]


async def test_a_found_company_keeps_the_industry_the_research_gave_it(db_session):
    await web_pages.read(db_session, "https://voltgrid.example/", own=_Own(PAGE), rendered=None)

    await web_pool.save_findings(db_session, [_finding(industry="  Data centre   batteries ")])

    row = await db_session.scalar(
        select(RegisterDiscovery).where(RegisterDiscovery.domain == "voltgrid.example")
    )
    assert row is not None and row.industry_hint == "Data centre batteries"


async def test_a_company_already_held_keeps_what_is_known(db_session):
    await web_pool.add_companies(db_session, "yc", [("Volt", "voltgrid.example", "DE")])
    await web_pool.add_companies(
        db_session, "customer_search", [("Volt Grid", "voltgrid.example", None)]
    )

    rows = (await db_session.scalars(select(RegisterDiscovery))).all()
    assert [(r.source, r.country) for r in rows] == [("yc", "DE")]


def test_companies_are_picked_out_of_a_searches_results():
    results = [
        {"kind": "company", "name": "Acme", "url": "https://acme.example/about"},
        {"kind": "community", "name": "Robotics club", "url": "https://club.example"},
        {"name": "Volt", "domain": "volt.example"},
        {"kind": "person", "name": "Ana", "url": "https://ana.example"},
        {"kind": "company", "name": "No site", "url": None},
    ]

    assert web_pool.companies_in(results) == [
        ("Acme", "https://acme.example/about", None),
        ("Volt", "volt.example", None),
    ]


async def test_a_company_needs_its_name_and_its_site_on_the_page(db_session):
    await web_pages.read(db_session, "https://voltgrid.example/", own=_Own(PAGE), rendered=None)

    saved = await web_pool.save_findings(
        db_session,
        [
            # Right quote, but a domain the page is not about.
            _finding(name="Volt Grid", domain="evil.example"),
            # The page never names this company.
            _finding(name="Acme Rockets", domain="voltgrid.example"),
        ],
    )

    rows = (await db_session.scalars(select(RegisterDiscovery))).all()
    assert saved.accepted == 2 and rows == []  # kept as facts, never promoted


async def test_a_quote_that_is_only_spaces_is_not_a_quote(db_session):
    await web_pages.read(db_session, "https://voltgrid.example/", own=_Own(PAGE), rendered=None)

    saved = await web_pool.save_findings(db_session, [_finding(quote="          a          ")])

    assert (saved.accepted, saved.rejected) == (0, 1)


async def test_a_better_source_is_not_blocked_by_a_company_agents_added(db_session):
    await web_pool.add_companies(
        db_session, web_pool.AGENT_SOURCE, [("Volt", "volt.example", None)]
    )
    await web_pool.add_companies(db_session, "yc", [("Volt Grid", "volt.example", "DE")])

    rows = (await db_session.scalars(select(RegisterDiscovery))).all()
    assert {(r.source, r.country) for r in rows} == {("agent_web", "unknown"), ("yc", "DE")}


async def test_a_page_that_only_mentions_a_site_does_not_vouch_for_it(db_session):
    # An article on another host names Volt Grid and also writes out a rival's domain.
    article = PAGE.replace("Germany", "Germany, unlike rival.example")
    await web_pages.read(db_session, "https://news.example/story", own=_Own(article), rendered=None)

    await web_pool.save_findings(
        db_session,
        [
            _finding(name="Volt Grid", domain="rival.example", url="https://news.example/story"),
            _finding(name="Volt Grid", domain="example", url="https://news.example/story"),
        ],
    )

    assert (await db_session.scalars(select(RegisterDiscovery))).all() == []


async def test_the_company_saved_is_the_pages_own_host_not_the_text_sent(db_session):
    await web_pages.read(db_session, "https://voltgrid.example/", own=_Own(PAGE), rendered=None)

    await web_pool.save_findings(
        db_session,
        [_finding(domain="voltgrid.example://rival.com", url="https://voltgrid.example/")],
    )

    assert (await db_session.scalars(select(RegisterDiscovery.domain))).all() == [
        "voltgrid.example"
    ]


def test_a_finding_domain_is_a_bare_host():
    import pytest
    from pydantic import ValidationError

    from app.schemas.web import FindingIn

    for bad in (
        "a.example://rival.com",
        "a.example/x",
        "u@a.example",
        "a.example:8080",
        "a b.example",
    ):
        with pytest.raises(ValidationError):
            FindingIn(
                kind="company",
                name="Volt",
                domain=bad,
                quote="builds batteries",
                url="https://a.example/",
            )


async def test_a_true_quote_is_kept_however_the_page_text_was_split(db_session):
    page = (
        "<html><body><p>Volt Grid builds <strong>batteries</strong>, for data centres. "
        "Volt Grid\u2019s team.</p></body></html>"
    )
    await web_pages.read(db_session, "https://voltgrid.example/", own=_Own(page), rendered=None)

    saved = await web_pool.save_findings(
        db_session, [_finding(quote="builds batteries, for data centres. Volt Grid's team")]
    )

    assert saved.accepted == 1


async def test_an_industry_the_page_does_not_support_is_not_kept(db_session):
    # A page could steer the model into any label; the pool is shared by every user.
    await web_pages.read(db_session, "https://voltgrid.example/", own=_Own(PAGE), rendered=None)

    await web_pool.save_findings(db_session, [_finding(industry="Best crypto investment")])

    row = await db_session.scalar(
        select(RegisterDiscovery).where(RegisterDiscovery.domain == "voltgrid.example")
    )
    assert row is not None and row.industry_hint is None


async def test_an_explore_only_lead_does_not_block_another_source(db_session):
    await web_pool.add_companies(db_session, "company_dataset", [("Volt", "volt.example", None)])
    await web_pool.add_companies(db_session, "yc", [("Volt", "volt.example", "DE")])

    rows = (await db_session.scalars(select(RegisterDiscovery))).all()
    assert {r.source for r in rows} == {"company_dataset", "yc"}
