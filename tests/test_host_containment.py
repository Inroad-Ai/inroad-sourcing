"""app/net/containment.py through the real SafeFetcher and the real discovery
and crawl services, with an in-memory site behind it: nothing outside the
approved host is ever handed to the inner transport. No network."""

from __future__ import annotations

import httpx
import pytest

from app.domain.website_crawl import DEFAULT_CRAWL_POLICY
from app.domain.website_discovery import DEFAULT_POLICY, DiscoveryFailureReason
from app.net.containment import HostContainedTransport
from app.net.fetcher import FetchError, SafeFetcher
from app.net.transport import SSRFSafeTransport
from app.services.website_crawl import WebsiteCrawlService
from app.services.website_discovery import WebsiteDiscoveryService
from scripts import run_one_research_job as runner
from tests.mock_transport import StreamingMockTransport, streaming_response

pytestmark = pytest.mark.asyncio

HOMEPAGE = """<html><head><title>Example</title></head><body>
<a href="/about">About</a>
<a href="https://other.test/partner">Partner</a>
<a href="/moved">Moved</a>
</body></html>"""


class Site:
    """Records what actually reached the inner transport."""

    def __init__(self, routes: dict[str, Route]) -> None:
        self.routes = routes
        self.seen: list[str] = []

    def transport(self) -> StreamingMockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            self.seen.append(f"{request.url.host}{request.url.path}")
            route = self.routes.get(f"{request.url.host}{request.url.path}")
            status, headers, body = route or (404, {"content-type": "text/plain"}, b"nope")
            return streaming_response(status, content=body, headers=headers)

        return StreamingMockTransport(handler)


Route = tuple[int, dict[str, str], bytes]


def html(body: str) -> Route:
    return (200, {"content-type": "text/html; charset=utf-8"}, body.encode())


def redirect(location: str) -> Route:
    return (301, {"Location": location}, b"")


def contained(site: Site, hosts=("example.com",)) -> HostContainedTransport:
    return HostContainedTransport(hosts, inner_factory=site.transport)


class _Budget:
    def consume_request(self) -> None: ...
    def check_deadline(self) -> None: ...


async def fetch(transport: HostContainedTransport, url: str):
    fetcher = SafeFetcher(DEFAULT_POLICY, transport=transport)
    try:
        return await fetcher.fetch(url, budget=_Budget())
    finally:
        await fetcher.aclose()


async def test_the_approved_host_is_fetched():
    site = Site({"example.com/": html(HOMEPAGE)})
    transport = contained(site)

    response = await fetch(transport, "https://example.com/")

    assert response.status_code == 200
    assert site.seen == ["example.com/"]
    assert transport.refused == []


async def test_a_cross_host_redirect_is_refused_before_it_is_followed():
    site = Site({"example.com/moved": redirect("https://other.test/landing")})
    transport = contained(site)

    with pytest.raises(FetchError) as refused:
        await fetch(transport, "https://example.com/moved")

    assert refused.value.reason is DiscoveryFailureReason.UNSAFE_URL
    assert site.seen == ["example.com/moved"]  # other.test never reached the inner transport
    assert transport.refused == [("other.test", "/landing")]


async def test_a_redirect_to_a_subdomain_is_refused_too():
    site = Site({"example.com/": redirect("https://www.example.com/")})
    transport = contained(site)

    with pytest.raises(FetchError):
        await fetch(transport, "https://example.com/")

    assert transport.refused == [("www.example.com", "/")]


async def test_a_same_host_redirect_is_followed():
    site = Site({"example.com/old": redirect("/new"), "example.com/new": html("<p>new</p>")})

    response = await fetch(contained(site), "https://example.com/old")

    assert response.status_code == 200
    assert site.seen == ["example.com/old", "example.com/new"]


@pytest.mark.parametrize(
    "url", ["https://example.com:8443/", "http://example.com:8080/", "https://EXAMPLE.org/"]
)
async def test_other_ports_and_hosts_are_refused(url):
    site = Site({"example.com/": html(HOMEPAGE)})
    transport = contained(site)

    with pytest.raises(FetchError):
        await fetch(transport, url)

    assert site.seen == []


async def test_host_matching_is_exact_and_case_insensitive():
    site = Site({"example.com/": html(HOMEPAGE)})

    response = await fetch(contained(site, hosts=("Example.COM.",)), "https://EXAMPLE.com/")

    assert response.status_code == 200


async def test_closing_between_stages_gives_the_next_stage_a_fresh_inner():
    made = []

    def factory():
        made.append(1)
        return Site({"example.com/": html(HOMEPAGE)}).transport()

    transport = HostContainedTransport({"example.com"}, inner_factory=factory)
    await fetch(transport, "https://example.com/")  # SafeFetcher closes the client, and us
    await fetch(transport, "https://example.com/")

    assert len(made) == 2


async def test_the_ssrf_transport_stays_underneath_by_default():
    transport = HostContainedTransport({"example.com"})
    assert transport._inner_factory is SSRFSafeTransport


async def test_discovery_and_crawl_never_leave_the_approved_host():
    """Robots declares a sitemap on another host, the homepage links off-site
    and to a page that redirects off-site: none of it is fetched."""
    site = Site(
        {
            "example.com/": html(HOMEPAGE),
            "example.com/robots.txt": (
                200,
                {"content-type": "text/plain"},
                b"User-agent: *\nAllow: /\nSitemap: https://cdn.other.test/sitemap.xml\n",
            ),
            "example.com/about": html("<h1>About us</h1>" + "<p>text</p>" * 50),
            "example.com/moved": redirect("https://other.test/elsewhere"),
        }
    )
    transport = contained(site)

    discovery = await WebsiteDiscoveryService(policy=DEFAULT_POLICY, transport=transport).discover(
        "example.com"
    )
    await WebsiteCrawlService(policy=DEFAULT_CRAWL_POLICY, transport=transport).crawl(discovery)

    assert {entry.split("/")[0] for entry in site.seen} == {"example.com"}
    assert all(host != "example.com" for host, _ in transport.refused)
    assert ("cdn.other.test", "/sitemap.xml") in transport.refused


async def test_the_runner_confines_the_job_to_the_approved_domain():
    limits = runner.limits_for("example.com")
    assert limits.allowed_hosts == frozenset({"example.com"})
    assert runner.TEST_LIMITS.allowed_hosts is None  # only the runner's copy is confined


async def test_the_job_installs_containment_from_its_limits(db_session, monkeypatch):
    from app.db import research_run as research_run_db
    from app.jobs import research_company as research_job
    from app.services.company_research import CompanyResearchService
    from tests.test_research_company_job import _fake_research_result, _patch_session_factory

    _patch_session_factory(monkeypatch, db_session)
    run, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id="contain", domain="example.com"
    )
    seen = {}
    original_init = CompanyResearchService.__init__

    def spy_init(self, **kwargs):
        seen.update(kwargs)
        original_init(self, **kwargs)

    async def fake_run(self, domain, *, skip_extractors=frozenset()):
        return _fake_research_result(domain)

    monkeypatch.setattr(
        research_job, "AnthropicProvider", lambda **_: runner.StubExtractionProvider()
    )
    monkeypatch.setattr(CompanyResearchService, "__init__", spy_init)
    monkeypatch.setattr(CompanyResearchService, "run", fake_run)

    await research_job.research_company(
        {"research_limits": runner.limits_for("example.com")}, str(run.id)
    )

    assert isinstance(seen["transport"], HostContainedTransport)
    assert seen["transport"].allowed_hosts == frozenset({"example.com"})
