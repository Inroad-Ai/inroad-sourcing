"""The first-party people provider against a scripted site (DESIGN.md 6):
robots first, host pinning, per-hop robots, directives, candidate order and
revalidation, probes only as a last resort, outcomes, exact budget
accounting, and no fetch of anything extracted."""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest

import app.services.first_party_people as provider_module
from app.domain.people_budget import PeopleBudget
from app.domain.people_outcomes import PeopleFailureCode as F
from app.domain.people_outcomes import PeopleProviderOutcome as O
from app.domain.people_policy import DEFAULT_PEOPLE_POLICY, PeopleCollectionPolicy
from app.people.scope import PeopleSiteHints
from app.services.first_party_people import FirstPartyPeopleProvider
from tests.first_party_site import Site
from tests.people_corpus import DOMAIN, TEAM_PAGE, card, grid, page

pytestmark = pytest.mark.asyncio

ROOT = f"https://{DOMAIN}"
WWW = f"https://www.{DOMAIN}"
HOME = page(
    '<a href="/team">Our Team</a><a href="/about">About us</a><a href="/careers">Careers</a>'
)


def site() -> Site:
    return Site().robots().html(f"{ROOT}/", HOME).html(f"{ROOT}/team", TEAM_PAGE)


async def collect(
    site: Site, *, hints: PeopleSiteHints | None = None, policy=DEFAULT_PEOPLE_POLICY
):
    budget = PeopleBudget(policy)
    provider = FirstPartyPeopleProvider(policy=policy, transport=site.transport())
    result = await provider.collect(domain=DOMAIN, budget=budget, hints=hints)
    return result, budget


# --- happy path --------------------------------------------------------------


async def test_reads_people_pages_and_returns_a_typed_batch():
    s = site()
    result, budget = await collect(s)
    assert result.report.outcome is O.SUCCEEDED
    assert len(result.batch.people) == 7
    assert result.batch.domain == DOMAIN
    assert result.report.stats.pages_read == 1  # /about is a 404 here: gone, not a failure
    assert s.hits[0] == f"{ROOT}/robots.txt" and s.hits[1] == f"{ROOT}/"
    assert f"{ROOT}/careers" not in s.hits


async def test_every_request_is_charged_including_retries_and_redirects():
    s = site()
    s.sequence(
        f"{ROOT}/team",
        lambda _r: __import__("tests.mock_transport", fromlist=["x"]).streaming_response(503),
        lambda _r: __import__("tests.mock_transport", fromlist=["x"]).streaming_response(
            301, headers={"location": f"{ROOT}/people"}
        ),
    )
    s.html(f"{ROOT}/people", TEAM_PAGE)
    result, budget = await collect(s)
    assert budget.requests_made == len(s.hits) == result.report.stats.requests_made
    assert result.report.outcome is O.SUCCEEDED


async def test_nothing_extracted_is_ever_requested():
    s = site()
    await collect(s)
    assert not any("linkedin" in hit or "mailto" in hit or "@" in hit for hit in s.hits)
    assert all(hit.startswith(ROOT) for hit in s.hits)


# --- robots ------------------------------------------------------------------


@pytest.mark.parametrize("status", [500, 503, 429])
async def test_unavailable_robots_means_complete_disallow(status):
    s = Site().robots(status=status).html(f"{ROOT}/", HOME)
    result, budget = await collect(s)
    assert result.report.outcome is O.FAILED
    assert result.report.failure_code is F.ROBOTS_UNAVAILABLE
    assert f"{ROOT}/" not in s.hits
    assert budget.requests_made == len(s.hits)


async def test_missing_robots_means_no_restrictions():
    s = Site().robots(status=404).html(f"{ROOT}/", HOME).html(f"{ROOT}/team", TEAM_PAGE)
    result, _ = await collect(s)
    assert result.report.outcome is O.SUCCEEDED


async def test_robots_disallowing_the_site_stops_before_the_homepage():
    s = Site().robots("User-agent: *\nDisallow: /\n").html(f"{ROOT}/", HOME)
    result, _ = await collect(s)
    assert result.report.failure_code is F.ROBOTS_DISALLOWED
    assert s.hits == [f"{ROOT}/robots.txt"]


async def test_robots_disallowed_people_page_is_blocked_not_empty():
    s = site().robots("User-agent: *\nDisallow: /team\nDisallow: /about\n")
    result, _ = await collect(s)
    assert result.report.outcome is O.FAILED
    assert result.report.failure_code is F.ROBOTS_DISALLOWED
    assert f"{ROOT}/team" not in s.hits


async def test_redirect_into_a_disallowed_path_is_never_followed():
    s = site().robots("User-agent: *\nDisallow: /private\n")
    s.status(f"{ROOT}/team", 302, location=f"{ROOT}/private/team")
    result, _ = await collect(s)
    assert f"{ROOT}/private/team" not in s.hits
    assert result.report.outcome is O.FAILED and result.report.failure_code is F.ROBOTS_DISALLOWED


# --- host pinning ------------------------------------------------------------


async def test_apex_to_www_reads_the_www_robots_before_the_www_homepage():
    s = Site().robots().status(f"{ROOT}/", 301, location=f"{WWW}/")
    s.html(f"{WWW}/robots.txt", "User-agent: *\nAllow: /\n")
    s.html(f"{WWW}/", HOME).html(f"{WWW}/team", TEAM_PAGE)
    result, _ = await collect(s)
    assert s.hits[:4] == [f"{ROOT}/robots.txt", f"{ROOT}/", f"{WWW}/robots.txt", f"{WWW}/"]
    assert result.report.outcome is O.SUCCEEDED
    assert all(url.startswith(WWW) for url in s.hits[4:])


async def test_homepage_redirect_off_site_ends_the_run():
    s = Site().robots().status(f"{ROOT}/", 301, location="https://other.test/")
    result, _ = await collect(s)
    assert result.report.outcome is O.FAILED
    assert result.report.failure_code is F.REDIRECT_REJECTED
    assert not any("other.test" in hit for hit in s.hits)


async def test_page_redirect_off_site_is_never_followed():
    s = site()
    s.status(f"{ROOT}/team", 302, location="https://evil.test/team")
    result, _ = await collect(s)
    assert not any("evil.test" in hit for hit in s.hits)
    assert result.report.outcome is O.FAILED


# --- directives --------------------------------------------------------------


async def test_meta_noindex_page_is_skipped_entirely():
    s = site().html(
        f"{ROOT}/team", TEAM_PAGE.replace("<head>", '<head><meta name="robots" content="noindex">')
    )
    result, _ = await collect(s)
    assert result.report.failure_code is F.ROBOTS_DISALLOWED
    assert result.report.stats.pages_skipped_by_directive == 1
    assert result.batch.people == ()


async def test_x_robots_tag_for_us_skips_the_page():
    s = site().html(f"{ROOT}/team", TEAM_PAGE, robots_tags=("InroadSourcingBot: noarchive",))
    result, _ = await collect(s)
    assert result.batch.people == ()


async def test_x_robots_tag_for_another_crawler_does_not():
    s = site().html(f"{ROOT}/team", TEAM_PAGE, robots_tags=("googlebot: noindex",))
    result, _ = await collect(s)
    assert len(result.batch.people) == 7


# --- candidates --------------------------------------------------------------


async def test_probes_run_only_when_nothing_else_was_found():
    s = Site().robots().html(f"{ROOT}/", page("<p>Welcome</p>")).html(f"{ROOT}/team", TEAM_PAGE)
    result, _ = await collect(s)
    assert f"{ROOT}/team" in s.hits and result.report.outcome is O.SUCCEEDED
    with_links = site()
    await collect(with_links)
    assert f"{ROOT}/leadership" not in with_links.hits  # a probe; links were enough


async def test_no_pages_anywhere_is_no_sources():
    s = Site().robots().html(f"{ROOT}/", page("<p>Welcome</p>"))
    result, _ = await collect(s)
    assert result.report.outcome is O.NO_SOURCES
    probes = [hit for hit in s.hits if hit.endswith(("/team", "/about", "/leadership"))]
    # Exactly the three fixed probes, leadership first (people-page priority).
    assert probes == [f"{ROOT}/leadership", f"{ROOT}/team", f"{ROOT}/about"]


async def test_a_people_page_with_nobody_is_an_empty_success():
    s = site().html(f"{ROOT}/team", page("<p>We are a small team of builders.</p>"))
    result, _ = await collect(s)
    assert result.report.outcome is O.SUCCEEDED
    assert result.batch.people == () and result.report.stats.pages_read == 1


async def test_hints_are_revalidated_against_this_run():
    s = site().html(
        f"{ROOT}/leadership", page(grid(card("Kim Lee", "CFO"), card("Mei Chen", "COO")))
    )
    hints = PeopleSiteHints(
        registry_urls=("https://evil.test/team", f"{ROOT}/leadership"),
        stored_root_url="https://acme-old.test/",
        stored_urls=("https://acme-old.test/board",),
    )
    result, _ = await collect(s, hints=hints)
    assert not any("evil.test" in hit or "acme-old" in hit for hit in s.hits)
    assert s.hits.index(f"{ROOT}/leadership") < s.hits.index(f"{ROOT}/team")  # registry first
    assert result.report.stats.pages_rejected_scope >= 1


async def test_one_hop_from_an_about_page():
    home = page('<a href="/about">About us</a>')
    about = page('<p>We are Acme.</p><a href="/about/leadership">Leadership</a>')
    leaders = page(grid(card("Kim Lee", "CFO"), card("Mei Chen", "COO")))
    s = Site().robots().html(f"{ROOT}/", home).html(f"{ROOT}/about", about)
    s.html(f"{ROOT}/about/leadership", leaders)
    result, _ = await collect(s)
    assert {p.display_name for p in result.batch.people} == {"Kim Lee", "Mei Chen"}


# --- outcomes ----------------------------------------------------------------


async def test_one_failed_page_makes_the_run_partial():
    s = site().html(
        f"{ROOT}/", page('<a href="/team">Team</a><a href="/leadership">Leadership</a>')
    )
    s.status(f"{ROOT}/leadership", 500)
    result, budget = await collect(s)
    assert result.report.outcome is O.PARTIAL
    assert result.report.failure_code is F.PROVIDER_UNAVAILABLE
    assert len(result.batch.people) == 7 and budget.requests_made == len(s.hits)


async def test_running_out_of_budget_keeps_what_was_read():
    from dataclasses import replace

    tight = replace(
        DEFAULT_PEOPLE_POLICY.limits_for(provider_module.FP),
        max_requests=8,
        max_requests_per_host=8,
        max_probes=0,
        max_one_hop_pages=0,
    )
    policy = PeopleCollectionPolicy(max_total_requests=8, providers={provider_module.FP: tight})
    s = site().html(
        f"{ROOT}/",
        page("".join(f'<a href="/team/{i}">Our Team</a>' for i in range(6))),
    )
    for i in range(6):
        s.html(
            f"{ROOT}/team/{i}",
            page(
                grid(
                    card(f"Person Number{chr(65 + i)}", "CTO"),
                    card(f"Other Person{chr(65 + i)}", "CFO"),
                )
            ),
        )
    s.routes[f"{ROOT}/team/2"] = lambda _r: __import__(
        "tests.mock_transport", fromlist=["x"]
    ).streaming_response(503)
    result, budget = await collect(s, policy=policy)
    assert budget.requests_made == len(s.hits) == 8
    assert result.report.outcome is O.PARTIAL
    assert result.report.failure_code is F.BUDGET_EXHAUSTED


async def test_logs_never_carry_people_data(caplog):
    """The application's own logs. httpx's INFO request log (a full URL) is
    a platform-wide logging setting, reported as an enablement blocker."""
    caplog.set_level(logging.DEBUG)
    await collect(site())
    text = " ".join(
        f"{record.getMessage()} {getattr(record, 'extra_fields', '')}"
        for record in caplog.records
        if record.name.startswith("app.")
    )
    for value in ("Jane", "Doe", f"jane@{DOMAIN}", "linkedin", "/team"):
        assert value not in text


# --- structure ---------------------------------------------------------------


def _source() -> str:
    return Path(provider_module.__file__).read_text()


async def test_the_provider_has_one_fetch_call_site_and_it_takes_a_fetch_target():
    tree = ast.parse(_source())
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "fetch"
    ]
    assert len(calls) == 1
    (call,) = calls
    assert ast.unparse(call.args[0]) == "target.url"
    fetch_def = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_fetch"
    )
    assert ast.unparse(fetch_def.args.args[1].annotation) == "FetchTarget"


async def test_no_sitemap_discovery_llm_or_vendor_path_is_reachable():
    imported = {
        node.module
        for node in ast.walk(ast.parse(_source()))
        if isinstance(node, ast.ImportFrom) and node.module
    }
    for forbidden in (
        "app.services.website_discovery",
        "app.discovery.sitemap_parser",
        "app.discovery.robots_parser",
        "app.crawl",
        "app.llm",
        "app.extraction",
    ):
        assert not any(name.startswith(forbidden) for name in imported), forbidden
    assert "sitemap" not in _source().lower().replace("no sitemap", "")


async def test_at_most_one_page_is_added_one_hop_from_an_about_page():
    home = page('<a href="/about">About us</a>')
    about = page('<a href="/about/leadership">Leadership</a><a href="/about/board">Board</a>')
    leaders = page(grid(card("Kim Lee", "CFO"), card("Mei Chen", "COO")))
    s = Site().robots().html(f"{ROOT}/", home).html(f"{ROOT}/about", about)
    s.html(f"{ROOT}/about/leadership", leaders).html(f"{ROOT}/about/board", leaders)
    await collect(s)
    assert f"{ROOT}/about/leadership" in s.hits  # leadership outranks board
    assert f"{ROOT}/about/board" not in s.hits


async def test_redirect_hops_off_the_site_host_are_refused_by_the_hop_check():
    from app.discovery.robots_policy import RobotsPolicy
    from app.people.scope import CurrentSite
    from app.services.first_party_people import _Run

    run = _Run(None, DOMAIN, PeopleBudget(DEFAULT_PEOPLE_POLICY), PeopleSiteHints(), None)  # type: ignore[arg-type]
    run.site = CurrentSite(DOMAIN, DOMAIN)
    run.robots = RobotsPolicy.allow_all()
    assert run._robots_allows(f"{ROOT}/team")
    assert not run._robots_allows("https://evil.test/team")
    assert not run._robots_allows(f"{WWW}/team")


async def test_the_one_hop_allowance_is_shared_across_about_pages():
    home = page('<a href="/about">About us</a><a href="/company">Company</a>')
    about = page('<a href="/about/leadership">Leadership</a>')
    company = page('<a href="/company/board">Board</a>')
    people_page = page(grid(card("Kim Lee", "CFO"), card("Mei Chen", "COO")))
    s = Site().robots().html(f"{ROOT}/", home).html(f"{ROOT}/about", about)
    s.html(f"{ROOT}/company", company)
    s.html(f"{ROOT}/about/leadership", people_page).html(f"{ROOT}/company/board", people_page)
    await collect(s)
    hops = [hit for hit in s.hits if hit.endswith(("/about/leadership", "/company/board"))]
    assert len(hops) == 1


async def test_a_parser_failure_is_isolated_to_its_page(monkeypatch):
    original = provider_module.extract_people

    def flaky(html, *, page_url, **kwargs):
        if page_url.endswith("/leadership"):
            raise RecursionError("pathological markup")
        return original(html, page_url=page_url, **kwargs)

    monkeypatch.setattr(provider_module, "extract_people", flaky)
    s = site().html(
        f"{ROOT}/", page('<a href="/team">Team</a><a href="/leadership">Leadership</a>')
    )
    s.html(f"{ROOT}/leadership", TEAM_PAGE)
    result, _ = await collect(s)
    assert result.report.outcome is O.PARTIAL
    assert result.report.failure_code is F.MALFORMED_CONTENT
    assert result.report.stats.pages_extraction_failed == 1 and len(result.batch.people) == 7


async def test_when_every_page_fails_to_parse_the_run_fails(monkeypatch):
    def broken(*args, **kwargs):
        raise RecursionError("pathological markup")

    monkeypatch.setattr(provider_module, "extract_people", broken)
    result, _ = await collect(site())
    assert result.report.outcome is O.FAILED
    assert result.report.failure_code is F.MALFORMED_CONTENT


async def test_page_states_are_counted():
    s = site().html(
        f"{ROOT}/", page('<a href="/team">Team</a><a href="/leadership">Leadership</a>')
    )
    s.html(f"{ROOT}/leadership", page("<p>Coming soon.</p>"))
    result, _ = await collect(s)
    stats = result.report.stats
    assert (stats.pages_confident, stats.pages_unsupported_layout) == (1, 1)
