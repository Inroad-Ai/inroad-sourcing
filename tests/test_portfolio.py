"""Investor portfolios (app/discovery/portfolio_page.py, app/db/portfolio.py,
app/services/portfolio_intake.py): reading a portfolio page, recording reads
against real Postgres, and one intake run against a fake investor site.
Every page is synthetic; each test is rolled back."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select

from app.db import portfolio as portfolio_db
from app.discovery.portfolio_page import PortfolioEntry, entries_from_links, entries_from_script
from app.domain.investors import BY_SLUG, Investor, PortfolioReader
from app.models.portfolio import PortfolioEntry as Row
from app.net.fetcher import SafeFetcher
from app.services import funding_index
from app.services.portfolio_intake import FETCH_POLICY, PortfolioIntake
from tests.hn_helpers import savepoint_sessions
from tests.mock_transport import streaming_response

PAGE = "https://vc.example/portfolio"


def card(domain: str, text: str) -> str:
    return f'<div class="card"><a href="https://{domain}/">{text}</a></div>'


def page(*cards: str, footer: str = "") -> str:
    return (
        "<html><body><nav><a href='/about'>About</a></nav>"
        f"<main><section class='grid'>{''.join(cards)}</section></main>"
        f"<footer>{footer}</footer></body></html>"
    )


# --- reading a page ---------------------------------------------------------------------


def test_the_grid_is_read_and_the_footer_is_not():
    html = page(
        card("acme.io", "Acme"),
        card("beta.ai", "Beta"),
        card("gamma.dev", "Gamma"),
        footer='<a href="https://partner.example/">Our partner</a>'
        '<a href="https://twitter.com/vc">Twitter</a>',
    )
    entries = entries_from_links(html, PAGE)
    assert [(e.name, e.domain) for e in entries] == [
        ("Acme", "acme.io"),
        ("Beta", "beta.ai"),
        ("Gamma", "gamma.dev"),
    ]


def test_sold_and_closed_companies_are_left_out_and_long_cards_have_no_name():
    html = page(
        card("live.io", "Live"),
        card("sold.io", "Sold EXITED FinTech"),
        card("bought.io", "Bought acq. by Kajabi"),
        card("blurb.io", "Seed Fintech Blurb builds payments for small shops everywhere"),
        card("linked.io", "Link to Linked's website"),
    )
    entries = {e.domain: e.name for e in entries_from_links(html, PAGE)}
    assert entries == {"live.io": "Live", "blurb.io": None, "linked.io": "Linked"}


def test_the_investors_own_site_and_platforms_are_never_companies():
    html = page(
        card("vc.example", "Us"),
        card("www.linkedin.com", "LinkedIn"),
        card("acme.io", "Acme"),
        card("app.acme.io", "Acme again"),
    )
    assert [e.domain for e in entries_from_links(html, PAGE)] == ["acme.io"]


def test_a_script_bundle_gives_names_and_websites():
    source = (
        'const p=[{name:"Alinia",logoUrl:"/a.png",websiteUrl:"https://alinia.ai",sector:"AI"},'
        '{name:"Zeta",websiteUrl:"https://www.askzeta.com"},{name:"Self",websiteUrl:"https://vc.example"}]'
    )
    assert entries_from_script(source, PAGE) == [
        PortfolioEntry("Alinia", "https://alinia.ai", "alinia.ai"),
        PortfolioEntry("Zeta", "https://www.askzeta.com", "askzeta.com"),
    ]


# --- recording reads --------------------------------------------------------------------


def entry(domain: str, name: str | None = None) -> PortfolioEntry:
    return PortfolioEntry(name=name, url=f"https://{domain}/", domain=domain)


def slug() -> str:
    return f"vc-{uuid.uuid4().hex[:8]}"


async def test_the_first_read_is_the_baseline_and_later_companies_are_new(db_session):
    investor, now = slug(), datetime.now(UTC)
    first = await portfolio_db.apply_read(
        db_session, slug=investor, entries=[entry("a.io"), entry("b.io")], now=now
    )
    later = await portfolio_db.apply_read(
        db_session,
        slug=investor,
        entries=[entry("a.io"), entry("b.io"), entry("c.io", "C")],
        now=now + timedelta(days=7),
    )
    assert (first.baseline, first.added) == (True, [])
    assert later.baseline is False
    assert [(domain, name) for _, domain, name in later.added] == [("c.io", "C")]


async def test_a_company_is_gone_only_after_two_reads_a_week_apart(db_session):
    investor, now = slug(), datetime.now(UTC)
    await portfolio_db.apply_read(
        db_session, slug=investor, entries=[entry("a.io"), entry("b.io")], now=now
    )
    once = await portfolio_db.apply_read(
        db_session, slug=investor, entries=[entry("a.io")], now=now + timedelta(days=1)
    )
    soon = await portfolio_db.apply_read(
        db_session, slug=investor, entries=[entry("a.io")], now=now + timedelta(days=3)
    )
    week = await portfolio_db.apply_read(
        db_session, slug=investor, entries=[entry("a.io")], now=now + timedelta(days=8)
    )
    assert (once.missing, soon.gone, week.gone) == (1, 0, 1)
    assert await portfolio_db.backers(db_session, domains=["a.io", "b.io"]) == {"a.io": [investor]}


async def test_companies_to_check_for_boards_are_each_checked_once(db_session):
    investor, now = slug(), datetime.now(UTC)
    domain = f"{uuid.uuid4().hex[:8]}.io"
    await portfolio_db.apply_read(db_session, slug=investor, entries=[entry(domain)], now=now)
    assert domain in await portfolio_db.domains_to_check(db_session, limit=10_000)
    await portfolio_db.mark_checked(db_session, domain=domain, boards=2, now=now)
    assert domain not in await portfolio_db.domains_to_check(db_session, limit=10_000)


# --- one intake run against a fake investor site ----------------------------------------


class FakeSite(httpx.AsyncBaseTransport):
    def __init__(self, html: str, robots: str = "User-agent: *\nAllow: /\n") -> None:
        self.html, self.robots, self.paths = html, robots, []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path == "/robots.txt":
            return streaming_response(
                200, content=self.robots.encode(), headers={"content-type": "text/plain"}
            )
        return streaming_response(
            200, content=self.html.encode(), headers={"content-type": "text/html"}
        )


def intake(db, site: FakeSite, investor: Investor) -> PortfolioIntake:  # type: ignore[no-untyped-def]
    return PortfolioIntake(
        investors=[investor],
        sessions=savepoint_sessions(db),
        fetcher_factory=lambda: SafeFetcher(FETCH_POLICY, transport=site),
        board_checks=0,
    )


def an_investor() -> Investor:
    return Investor(slug(), "Example VC", "https://vc.example/portfolio", PortfolioReader.LINKS,
                    "Global", "seed", datetime.now(UTC).date())  # fmt: skip


async def test_a_company_new_to_the_portfolio_starts_a_funding_round(db_session):
    investor = BY_SLUG["afore"]  # registered, so its name and page are known
    a, b = f"a{uuid.uuid4().hex[:6]}.io", f"b{uuid.uuid4().hex[:6]}.io"
    site = FakeSite(page(card(a, "A"), card(f"x{a}", "X")))
    first = await intake(db_session, site, investor).run(force=True)
    site.html = page(card(a, "A"), card(f"x{a}", "X"), card(b, "Bee"))
    second = await intake(db_session, site, investor).run(force=True)

    assert (first.investors[0].outcome, second.investors[0].outcome) == ("baseline", "complete")
    assert second.investors[0].added == 1
    page_ = await funding_index.list_rounds(db_session, since=None, limit=100, cursor=None)
    (round_,) = [item for item in page_.items if item.domain == b]
    assert round_.date_basis == "observed" and round_.company_name == "Bee"
    assert round_.sources[0].provider == "investor_portfolio"
    assert round_.sources[0].title == "New to Afore Capital's portfolio"
    assert round_.sources[0].url == investor.portfolio_url
    assert round_.backed_by == ["Afore Capital"]


async def test_a_page_robots_txt_forbids_is_never_read(db_session):
    site = FakeSite(page(card("a.io", "A")), robots="User-agent: *\nDisallow: /portfolio\n")
    report = await intake(db_session, site, an_investor()).run(force=True)
    assert report.investors[0].outcome == "blocked"
    assert site.paths == ["/robots.txt"]


async def test_a_read_that_suddenly_finds_far_fewer_changes_nothing(db_session):
    investor = an_investor()
    domains = [f"c{i}{uuid.uuid4().hex[:4]}.io" for i in range(6)]
    site = FakeSite(page(*(card(d, d) for d in domains)))
    await intake(db_session, site, investor).run(force=True)
    site.html = page(card(domains[0], "one"))
    report = await intake(db_session, site, investor).run(force=True)
    assert report.investors[0].outcome == "suspect"
    rows = (
        await db_session.execute(select(Row).where(Row.investor_slug == investor.slug))
    ).scalars()
    assert all(row.missing_since is None for row in rows)


def test_a_status_word_on_every_card_is_template_text_not_a_status():
    html = page(*(card(f"c{i}.io", f"C{i} EXITED Seed Fintech") for i in range(5)))
    assert len(entries_from_links(html, PAGE)) == 5


async def test_a_company_is_backed_under_the_domain_its_site_moved_to(db_session):
    investor, now = slug(), datetime.now(UTC)
    old = f"{uuid.uuid4().hex[:8]}.eu"
    new = old.replace(".eu", ".com")
    await portfolio_db.apply_read(db_session, slug=investor, entries=[entry(old)], now=now)
    await portfolio_db.mark_checked(db_session, domain=old, boards=0, now=now, site_domain=new)
    found = await portfolio_db.backers(db_session, domains=[old, new])
    assert found == {old: [investor], new: [investor]}
