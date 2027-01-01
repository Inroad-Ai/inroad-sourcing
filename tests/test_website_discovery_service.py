"""WebsiteDiscoveryService: root resolution ordering, failure isolation,
budget-driven partial results, and representative real-world-shaped
fixture scenarios. All network-facing behavior goes through
StreamingMockTransport (see tests/mock_transport.py) - no live network."""

from __future__ import annotations

import gzip

import httpx
import pytest

from app.domain.website_discovery import DiscoveryFailureReason, DiscoveryPolicy
from app.services.website_discovery import WebsiteDiscoveryService
from tests.mock_transport import StreamingMockTransport, streaming_response

pytestmark = pytest.mark.asyncio

_SMALL_STARTUP_HTML = b"""
<html><head><title>Acme</title></head>
<body>
<a href="/about">About</a>
<a href="/careers">Careers</a>
</body></html>
"""

_SAAS_HTML = b"""
<html><head><title>SaaSCo</title></head>
<body>
<a href="/about">About</a>
<a href="/careers">Careers</a>
<a href="/products">Products</a>
<a href="/blog">Blog</a>
<a href="mailto:hi@saasco.com">Email us</a>
<a href="https://boards.greenhouse.io/saasco">Open roles</a>
</body></html>
"""

_SAAS_ROBOTS = b"Sitemap: https://saasco.com/sitemap.xml\n"

_SAAS_SITEMAP = (
    b'<?xml version="1.0"?><urlset>'
    b"<url><loc>https://saasco.com/about</loc></url>"
    b"<url><loc>https://saasco.com/careers</loc></url>"
    b"<url><loc>https://saasco.com/team</loc></url>"
    b"</urlset>"
)


async def _run_discovery(handler, domain: str, *, policy: DiscoveryPolicy | None = None):
    transport = StreamingMockTransport(handler)
    service = WebsiteDiscoveryService(policy=policy or DiscoveryPolicy(), transport=transport)
    return await service.discover(domain)


# --- Root resolution ordering -----------------------------------------


async def test_robots_read_on_both_hosts_when_the_homepage_moves():
    """robots.txt of the requested host is read before its homepage; when the
    homepage lands on a different host, that host's robots.txt is read too,
    and the sitemap fallback comes from the NEW host."""
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(f"{request.url.host}{request.url.path}")
        if request.url.host == "old.example" and request.url.path == "/":
            return streaming_response(301, headers={"location": "https://new.example/"})
        if request.url.host == "new.example" and request.url.path == "/":
            return streaming_response(
                200,
                content=b"<html><title>New</title></html>",
                headers={"content-type": "text/html"},
            )
        if request.url.path in ("/robots.txt", "/sitemap.xml"):
            return streaming_response(404)
        raise AssertionError(f"unexpected request: {request.url}")

    result = await _run_discovery(handler, "old.example")

    assert result.root_url == "https://new.example/"
    assert requested == [
        "old.example/robots.txt",
        "old.example/",
        "new.example/",
        "new.example/robots.txt",
        "new.example/sitemap.xml",
    ]


# --- Failure isolation ---------------------------------------------------


async def test_homepage_failure_is_fatal():
    from app.domain.website_discovery import DiscoveryFatalError

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return streaming_response(404)
        return streaming_response(500)

    with pytest.raises(DiscoveryFatalError):
        await _run_discovery(handler, "broken.example")


@pytest.mark.parametrize("status", [500, 503, 429])
async def test_unreachable_robots_fetches_nothing_else(status):
    """RFC 9309: a 5xx or 429 robots.txt means the rules are unknown, so the
    homepage is never requested. Not fatal: the result is the root alone."""
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path == "/robots.txt":
            return streaming_response(status)
        raise AssertionError(f"unexpected request: {request.url}")

    result = await _run_discovery(handler, "example.com")
    assert set(requested) == {"/robots.txt"}
    assert [p.url for p in result.pages] == ["https://example.com/"]
    assert any(w.code == DiscoveryFailureReason.ROBOTS_UNAVAILABLE for w in result.warnings)


async def test_robots_network_failure_fetches_nothing_else():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            raise httpx.ConnectTimeout("down", request=request)
        raise AssertionError(f"unexpected request: {request.url}")

    result = await _run_discovery(handler, "example.com")
    assert [p.url for p in result.pages] == ["https://example.com/"]
    assert any(w.code == DiscoveryFailureReason.ROBOTS_UNAVAILABLE for w in result.warnings)


async def test_robots_disallowing_the_homepage_fetches_nothing_else():
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path == "/robots.txt":
            return streaming_response(
                200,
                content=b"User-agent: IntroLeeSourcingBot\nDisallow: /\n",
                headers={"content-type": "text/plain"},
            )
        raise AssertionError(f"unexpected request: {request.url}")

    result = await _run_discovery(handler, "example.com")
    assert requested == ["/robots.txt"]
    assert [p.url for p in result.pages] == ["https://example.com/"]
    assert result.stats.requests_made == 1
    assert any(w.code == DiscoveryFailureReason.ROBOTS_DISALLOWED for w in result.warnings)


@pytest.mark.parametrize(
    "robots",
    [
        lambda: streaming_response(403),
        lambda: streaming_response(
            200, content=b"<html>not a robots file</html>", headers={"content-type": "text/html"}
        ),
    ],
    ids=["4xx", "html-200"],
)
async def test_robots_4xx_or_html_means_no_restrictions(robots):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return robots()
        if request.url.path == "/":
            return streaming_response(
                200, content=_SMALL_STARTUP_HTML, headers={"content-type": "text/html"}
            )
        return streaming_response(404)

    result = await _run_discovery(handler, "example.com")
    assert len(result.pages) >= 1


async def test_disallowed_redirect_hop_on_the_same_host_is_not_followed():
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path == "/robots.txt":
            return streaming_response(
                200,
                content=b"User-agent: *\nDisallow: /members\n",
                headers={"content-type": "text/plain"},
            )
        if request.url.path == "/":
            return streaming_response(302, headers={"location": "https://example.com/members/home"})
        raise AssertionError(f"unexpected request: {request.url}")

    result = await _run_discovery(handler, "example.com")
    assert "/members/home" not in requested
    assert any(
        w.code == DiscoveryFailureReason.ROBOTS_DISALLOWED
        and w.url == "https://example.com/members/home"
        for w in result.warnings
    )


async def test_landing_host_robots_disallowing_the_landing_page_stops_there():
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(f"{request.url.host}{request.url.path}")
        if request.url.host == "old.example" and request.url.path == "/robots.txt":
            return streaming_response(404)
        if request.url.host == "old.example" and request.url.path == "/":
            return streaming_response(301, headers={"location": "https://new.example/"})
        if request.url.host == "new.example" and request.url.path == "/":
            return streaming_response(
                200,
                content=b"<html><title>New</title></html>",
                headers={"content-type": "text/html"},
            )
        if request.url.host == "new.example" and request.url.path == "/robots.txt":
            return streaming_response(
                200, content=b"User-agent: *\nDisallow: /\n", headers={"content-type": "text/plain"}
            )
        raise AssertionError(f"unexpected request: {request.url}")

    result = await _run_discovery(handler, "old.example")
    assert "new.example/sitemap.xml" not in requested
    assert [p.url for p in result.pages] == ["https://new.example/"]  # no homepage links used
    assert any(w.code == DiscoveryFailureReason.ROBOTS_DISALLOWED for w in result.warnings)


async def test_disallowed_sitemaps_are_skipped():
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path == "/":
            return streaming_response(
                200, content=_SMALL_STARTUP_HTML, headers={"content-type": "text/html"}
            )
        if request.url.path == "/robots.txt":
            return streaming_response(
                200,
                content=(
                    b"User-agent: *\nDisallow: /private/\n"
                    b"Sitemap: https://example.com/private/sitemap.xml\n"
                    b"Sitemap: https://example.com/public.xml\n"
                ),
                headers={"content-type": "text/plain"},
            )
        if request.url.path == "/public.xml":
            return streaming_response(
                200, content=_SAAS_SITEMAP, headers={"content-type": "application/xml"}
            )
        raise AssertionError(f"unexpected request: {request.url}")

    result = await _run_discovery(handler, "example.com")
    assert "/private/sitemap.xml" not in requested
    assert "/public.xml" in requested
    assert any(
        w.code == DiscoveryFailureReason.ROBOTS_DISALLOWED
        and w.url.endswith("/private/sitemap.xml")
        for w in result.warnings
    )


async def test_disallowed_fallback_sitemap_is_not_guessed():
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path == "/":
            return streaming_response(
                200, content=_SMALL_STARTUP_HTML, headers={"content-type": "text/html"}
            )
        if request.url.path == "/robots.txt":
            return streaming_response(
                200,
                content=b"User-agent: *\nDisallow: /sitemap.xml\n",
                headers={"content-type": "text/plain"},
            )
        raise AssertionError(f"unexpected request: {request.url}")

    result = await _run_discovery(handler, "example.com")
    assert requested == ["/robots.txt", "/"]
    assert len(result.pages) >= 1


async def test_sitemap_failure_is_a_warning_not_fatal():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return streaming_response(
                200, content=_SMALL_STARTUP_HTML, headers={"content-type": "text/html"}
            )
        if request.url.path == "/robots.txt":
            return streaming_response(
                200,
                content=b"Sitemap: https://example.com/sitemap.xml\n",
                headers={"content-type": "text/plain"},
            )
        if request.url.path == "/sitemap.xml":
            return streaming_response(500)
        raise AssertionError(f"unexpected request: {request.url}")

    result = await _run_discovery(handler, "example.com")
    assert any(w.source and w.source.value == "sitemap" for w in result.warnings)
    assert len(result.pages) >= 1


async def test_absent_robots_and_sitemap_produce_no_warnings():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return streaming_response(
                200, content=_SMALL_STARTUP_HTML, headers={"content-type": "text/html"}
            )
        return streaming_response(404)

    result = await _run_discovery(handler, "example.com")
    assert result.warnings == []


# --- Budget-driven partial results --------------------------------------


async def test_budget_exhaustion_returns_partial_result_with_limits_hit():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return streaming_response(
                200, content=_SAAS_HTML, headers={"content-type": "text/html"}
            )
        if request.url.path == "/robots.txt":
            return streaming_response(
                200, content=_SAAS_ROBOTS, headers={"content-type": "text/plain"}
            )
        if request.url.path == "/sitemap.xml":
            return streaming_response(
                200, content=_SAAS_SITEMAP, headers={"content-type": "application/xml"}
            )
        raise AssertionError(f"unexpected request: {request.url}")

    # max_total_requests=2 covers robots.txt (read first) and the homepage;
    # the sitemap hits the exhausted budget.
    policy = DiscoveryPolicy(max_total_requests=2)
    result = await _run_discovery(handler, "saasco.com", policy=policy)

    assert len(result.pages) >= 1  # homepage + homepage links still present
    assert any(
        DiscoveryFailureReason.DISCOVERY_BUDGET_EXHAUSTED in result.stats.limits_hit
        or w.code == DiscoveryFailureReason.DISCOVERY_BUDGET_EXHAUSTED
        for w in result.warnings
    )


async def test_max_sitemaps_limit_stops_processing_further_sitemaps():
    sitemap_index = (
        b'<?xml version="1.0"?><sitemapindex>'
        + b"".join(
            f"<sitemap><loc>https://big.example/sitemap{i}.xml</loc></sitemap>".encode()
            for i in range(10)
        )
        + b"</sitemapindex>"
    )
    child_sitemap = (
        b'<?xml version="1.0"?><urlset><url><loc>https://big.example/page</loc></url></urlset>'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return streaming_response(
                200,
                content=b"<html><title>Big</title></html>",
                headers={"content-type": "text/html"},
            )
        if request.url.path == "/robots.txt":
            return streaming_response(
                200,
                content=b"Sitemap: https://big.example/sitemap_index.xml\n",
                headers={"content-type": "text/plain"},
            )
        if request.url.path == "/sitemap_index.xml":
            return streaming_response(
                200, content=sitemap_index, headers={"content-type": "application/xml"}
            )
        if request.url.path.startswith("/sitemap") and request.url.path.endswith(".xml"):
            return streaming_response(
                200, content=child_sitemap, headers={"content-type": "application/xml"}
            )
        raise AssertionError(f"unexpected request: {request.url}")

    policy = DiscoveryPolicy(max_sitemaps=3, max_total_requests=100)
    result = await _run_discovery(handler, "big.example", policy=policy)

    assert DiscoveryFailureReason.SITEMAP_LIMIT_REACHED in result.stats.limits_hit
    assert result.stats.sitemaps_seen <= 4  # index + at most max_sitemaps children


# --- Representative fixture scenarios -----------------------------------


async def test_small_startup_no_robots_no_sitemap():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return streaming_response(
                200, content=_SMALL_STARTUP_HTML, headers={"content-type": "text/html"}
            )
        return streaming_response(404)

    result = await _run_discovery(handler, "startup.example")

    page_types = {p.page_type.value for p in result.pages}
    assert "careers" in page_types
    assert "about" in page_types
    assert result.warnings == []


async def test_saas_company_with_robots_and_sitemap_and_external_ats_link():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return streaming_response(
                200, content=_SAAS_HTML, headers={"content-type": "text/html"}
            )
        if request.url.path == "/robots.txt":
            return streaming_response(
                200, content=_SAAS_ROBOTS, headers={"content-type": "text/plain"}
            )
        if request.url.path == "/sitemap.xml":
            return streaming_response(
                200, content=_SAAS_SITEMAP, headers={"content-type": "application/xml"}
            )
        raise AssertionError(f"unexpected request: {request.url}")

    result = await _run_discovery(handler, "saasco.com")

    page_types = {p.page_type.value for p in result.pages}
    assert {"careers", "about", "products", "blog", "team"} <= page_types

    external_pages = [p for p in result.pages if p.scope.value == "external"]
    assert any("greenhouse" in p.url for p in external_pages)
    # The handler has no case for a greenhouse.io host and raises
    # AssertionError on any unexpected request - this test passing at all
    # proves the external ATS link was discovered but never fetched.


async def test_careers_subdomain_recorded_as_same_organization_not_fetched():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "careers.example.com":
            raise AssertionError("same-organization subdomain must never be fetched in this PR")
        if request.url.path == "/":
            html = b'<html><body><a href="https://careers.example.com/">Careers</a></body></html>'
            return streaming_response(200, content=html, headers={"content-type": "text/html"})
        return streaming_response(404)

    result = await _run_discovery(handler, "example.com")

    subdomain_pages = [p for p in result.pages if p.scope.value == "same_organization_subdomain"]
    assert len(subdomain_pages) == 1
    assert subdomain_pages[0].url == "https://careers.example.com/"


async def test_broken_site_timeout_like_malformed_sitemap():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return streaming_response(
                200, content=_SMALL_STARTUP_HTML, headers={"content-type": "text/html"}
            )
        if request.url.path == "/robots.txt":
            return streaming_response(
                200,
                content=b"Sitemap: https://broken.example/sitemap.xml\n",
                headers={"content-type": "text/plain"},
            )
        if request.url.path == "/sitemap.xml":
            return streaming_response(
                200, content=b"<urlset><not valid xml", headers={"content-type": "application/xml"}
            )
        raise AssertionError(f"unexpected request: {request.url}")

    result = await _run_discovery(handler, "broken.example")

    assert any(w.code == DiscoveryFailureReason.MALFORMED_SITEMAP for w in result.warnings)
    assert len(result.pages) >= 1  # homepage candidates survive


async def test_blog_heavy_site_still_surfaces_high_value_pages():
    blog_urls = "".join(
        f"<url><loc>https://blogheavy.example/blog/post-{i}</loc></url>" for i in range(200)
    )
    sitemap = f'<?xml version="1.0"?><urlset>{blog_urls}<url><loc>https://blogheavy.example/careers</loc></url></urlset>'.encode()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return streaming_response(
                200,
                content=b"<html><title>BlogHeavy</title></html>",
                headers={"content-type": "text/html"},
            )
        if request.url.path == "/robots.txt":
            return streaming_response(
                200,
                content=b"Sitemap: https://blogheavy.example/sitemap.xml\n",
                headers={"content-type": "text/plain"},
            )
        if request.url.path == "/sitemap.xml":
            return streaming_response(
                200, content=sitemap, headers={"content-type": "application/xml"}
            )
        raise AssertionError(f"unexpected request: {request.url}")

    policy = DiscoveryPolicy(max_total_requests=100, max_selected_pages=10)
    result = await _run_discovery(handler, "blogheavy.example", policy=policy)

    page_types = [p.page_type.value for p in result.pages]
    assert "careers" in page_types
    blog_count = page_types.count("blog")
    assert blog_count < len(result.pages)  # blog did not consume the entire result


async def test_malicious_redirect_to_private_ip_is_rejected():
    from app.domain.website_discovery import DiscoveryFatalError

    def handler(request: httpx.Request) -> httpx.Response:
        return streaming_response(301, headers={"location": "http://127.0.0.1/"})

    with pytest.raises(DiscoveryFatalError):
        await _run_discovery(handler, "malicious.example")


async def test_oversized_homepage_response_is_fatal_not_silently_truncated():
    from app.domain.website_discovery import DiscoveryFatalError

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return streaming_response(404)
        return streaming_response(
            200, content=b"x" * 10_000_000, headers={"content-type": "text/html"}
        )

    policy = DiscoveryPolicy(max_response_bytes=1000)
    with pytest.raises(DiscoveryFatalError):
        await _run_discovery(handler, "huge.example", policy=policy)


async def test_gzip_sitemap_is_parsed_correctly():
    sitemap_xml = (
        b'<?xml version="1.0"?><urlset>'
        b"<url><loc>https://gzipco.example/careers</loc></url>"
        b"</urlset>"
    )
    compressed = gzip.compress(sitemap_xml)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return streaming_response(
                200,
                content=b"<html><title>GzipCo</title></html>",
                headers={"content-type": "text/html"},
            )
        if request.url.path == "/robots.txt":
            return streaming_response(
                200,
                content=b"Sitemap: https://gzipco.example/sitemap.xml.gz\n",
                headers={"content-type": "text/plain"},
            )
        if request.url.path == "/sitemap.xml.gz":
            return streaming_response(
                200,
                content=compressed,
                headers={"content-type": "application/xml", "content-encoding": "gzip"},
            )
        raise AssertionError(f"unexpected request: {request.url}")

    result = await _run_discovery(handler, "gzipco.example")
    page_types = {p.page_type.value for p in result.pages}
    assert "careers" in page_types
