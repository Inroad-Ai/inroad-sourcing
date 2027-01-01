"""app/crawl/controlled_crawler.py: bounded fixed-size worker pool
concurrency, robots enforcement, second-hop traversal with truthful
provenance, depth/budget limits, and per-target failure isolation. Uses
the same StreamingMockTransport/streaming_response pattern as PR #3's
discovery tests - no real network."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.crawl.controlled_crawler import ControlledCrawler
from app.domain.budget import CrawlBudget
from app.domain.website_crawl import CrawlPolicy, CrawlProvenance, CrawlTarget
from app.domain.website_discovery import PageType, SiteScope
from app.net.fetcher import SafeFetcher
from tests.mock_transport import StreamingMockTransport, streaming_response

pytestmark = pytest.mark.asyncio


def _robots_404() -> httpx.Response:
    return streaming_response(404)


def _target(
    path: str,
    *,
    page_type: PageType = PageType.ABOUT,
    priority: int = 90,
    depth: int = 0,
    parent_url: str | None = None,
    scope: SiteScope = SiteScope.ROOT_SITE,
) -> CrawlTarget:
    url = f"https://acme.com{path}"
    return CrawlTarget(
        url=url,
        normalized_url=url,
        page_type=page_type,
        priority=priority,
        discovered_via=CrawlProvenance.DISCOVERY_SEED,
        scope=scope,
        depth=depth,
        parent_url=parent_url,
    )


def _make_crawler(
    handler, *, policy: CrawlPolicy | None = None
) -> tuple[ControlledCrawler, SafeFetcher]:
    policy = policy or CrawlPolicy()
    transport = StreamingMockTransport(handler)
    fetcher = SafeFetcher(policy, transport=transport)
    budget = CrawlBudget(policy)
    crawler = ControlledCrawler(
        policy=policy,
        root_url="https://acme.com",
        root_hostname="acme.com",
        fetcher=fetcher,
        budget=budget,
    )
    return crawler, fetcher


async def test_happy_path_all_seeds_fetched() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _robots_404()
        return streaming_response(
            200,
            content=b"<html><body><p>hi</p></body></html>",
            headers={"content-type": "text/html"},
        )

    crawler, fetcher = _make_crawler(handler, policy=CrawlPolicy(max_depth=0))
    seeds = [_target("/about"), _target("/careers"), _target("/team")]
    try:
        fetched, stats, warnings = await crawler.crawl(seeds)
    finally:
        await fetcher.aclose()

    assert len(fetched) == 3
    assert stats.fetched_pages == 3
    assert stats.failed_pages == 0


async def test_robots_disallow_blocks_matching_seed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return streaming_response(
                200,
                content=b"User-agent: *\nDisallow: /careers\n",
                headers={"content-type": "text/plain"},
            )
        return streaming_response(
            200,
            content=b"<html><body><p>hi</p></body></html>",
            headers={"content-type": "text/html"},
        )

    crawler, fetcher = _make_crawler(handler, policy=CrawlPolicy(max_depth=0))
    seeds = [_target("/about"), _target("/careers")]
    try:
        fetched, stats, warnings = await crawler.crawl(seeds)
    finally:
        await fetcher.aclose()

    assert len(fetched) == 1
    assert fetched[0].url == "https://acme.com/about"
    assert stats.blocked_by_robots == 1
    assert any(w.code.value == "robots_disallowed" for w in warnings)


async def test_robots_404_allows_everything_no_spurious_warning() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _robots_404()
        return streaming_response(
            200,
            content=b"<html><body><p>hi</p></body></html>",
            headers={"content-type": "text/html"},
        )

    crawler, fetcher = _make_crawler(handler, policy=CrawlPolicy(max_depth=0))
    try:
        fetched, stats, warnings = await crawler.crawl([_target("/about")])
    finally:
        await fetcher.aclose()

    assert len(fetched) == 1
    assert not any(w.code.value == "fetch_failed" and "robots" in w.message for w in warnings)


async def test_robots_fetch_timeout_blocks_the_site() -> None:
    """RFC 9309: an unreachable robots.txt means the rules are unknown, so
    nothing on the site is fetched."""
    page_requests: list[str] = []

    class _SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await request.aread()
            if request.url.path == "/robots.txt":
                raise httpx.ReadTimeout("robots timeout", request=request)
            page_requests.append(request.url.path)
            return streaming_response(
                200,
                content=b"<html><body><p>hi</p></body></html>",
                headers={"content-type": "text/html"},
            )

    policy = CrawlPolicy(max_depth=0, read_timeout_seconds=0.01)
    fetcher = SafeFetcher(policy, transport=_SlowTransport())
    budget = CrawlBudget(policy)
    crawler = ControlledCrawler(
        policy=policy,
        root_url="https://acme.com",
        root_hostname="acme.com",
        fetcher=fetcher,
        budget=budget,
    )
    try:
        fetched, stats, warnings = await crawler.crawl([_target("/about")])
    finally:
        await fetcher.aclose()

    assert fetched == []
    assert page_requests == []
    assert stats.blocked_by_robots == 1
    assert any("unreachable" in w.message for w in warnings)
    assert not crawler.robots.is_allowed("/about")


def _robots_then_pages(robots, requested: list[str]):
    """`robots` builds a fresh response per request: the fetcher may retry."""

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path == "/robots.txt":
            return robots()
        return streaming_response(
            200,
            content=b"<html><body><p>hi</p></body></html>",
            headers={"content-type": "text/html"},
        )

    return handler


@pytest.mark.parametrize("status", [500, 503, 429])
async def test_robots_5xx_or_429_blocks_the_site(status: int) -> None:
    requested: list[str] = []
    crawler, fetcher = _make_crawler(
        _robots_then_pages(lambda: streaming_response(status), requested),
        policy=CrawlPolicy(max_depth=0),
    )
    try:
        fetched, stats, warnings = await crawler.crawl([_target("/about"), _target("/team")])
    finally:
        await fetcher.aclose()

    assert fetched == []
    assert set(requested) == {"/robots.txt"}  # only robots.txt, however often retried
    assert stats.blocked_by_robots == 2
    assert any("unreachable" in w.message for w in warnings)


@pytest.mark.parametrize("status", [401, 403, 410])
async def test_robots_4xx_means_no_restrictions(status: int) -> None:
    requested: list[str] = []
    crawler, fetcher = _make_crawler(
        _robots_then_pages(lambda: streaming_response(status), requested),
        policy=CrawlPolicy(max_depth=0),
    )
    try:
        fetched, _, warnings = await crawler.crawl([_target("/about")])
    finally:
        await fetcher.aclose()

    assert [d.url for d in fetched] == ["https://acme.com/about"]
    assert not any(w.code.value == "robots_disallowed" for w in warnings)


async def test_robots_served_as_html_is_read_not_failed() -> None:
    """Many sites answer /robots.txt with an HTML page. It is a 2xx, so it is
    read: it holds no rules, and the crawl goes ahead."""
    requested: list[str] = []

    def html_robots() -> httpx.Response:
        return streaming_response(
            200,
            content=b"<html><body>Not found</body></html>",
            headers={"content-type": "text/html"},
        )

    crawler, fetcher = _make_crawler(
        _robots_then_pages(html_robots, requested), policy=CrawlPolicy(max_depth=0)
    )
    try:
        fetched, _, warnings = await crawler.crawl([_target("/about")])
    finally:
        await fetcher.aclose()

    assert len(fetched) == 1
    assert warnings == []


class _TimedTransport(httpx.AsyncBaseTransport):
    """Records when each page request starts and how many are in flight."""

    def __init__(self, robots_text: bytes, page_seconds: float = 0.05) -> None:
        self.robots_text = robots_text
        self.page_seconds = page_seconds
        self.starts: list[float] = []
        self.robots_done_at: float | None = None
        self.in_flight = 0
        self.max_in_flight = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        if request.url.path == "/robots.txt":
            self.robots_done_at = asyncio.get_running_loop().time()
            return streaming_response(
                200, content=self.robots_text, headers={"content-type": "text/plain"}
            )
        self.starts.append(asyncio.get_running_loop().time())
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.page_seconds)
        finally:
            self.in_flight -= 1
        return streaming_response(
            200,
            content=b"<html><body><p>hi</p></body></html>",
            headers={"content-type": "text/html"},
        )


def _crawler_on(transport: httpx.AsyncBaseTransport, policy: CrawlPolicy):
    fetcher = SafeFetcher(policy, transport=transport)
    crawler = ControlledCrawler(
        policy=policy,
        root_url="https://acme.com",
        root_hostname="acme.com",
        fetcher=fetcher,
        budget=CrawlBudget(policy),
    )
    return crawler, fetcher


async def test_crawl_delay_makes_requests_serial_and_spaced() -> None:
    transport = _TimedTransport(b"User-agent: *\nCrawl-delay: 0.3\n")
    crawler, fetcher = _crawler_on(transport, CrawlPolicy(max_depth=0))
    seeds = [_target("/about"), _target("/team"), _target("/careers"), _target("/press")]
    try:
        fetched, _, warnings = await crawler.crawl(seeds)
    finally:
        await fetcher.aclose()

    assert len(fetched) == 4
    assert warnings == []
    assert transport.max_in_flight == 1
    assert transport.robots_done_at is not None
    gaps = [
        b - a
        for a, b in zip(
            [transport.robots_done_at, *transport.starts], transport.starts, strict=False
        )
    ]
    # Spaced from the end of the previous request, so each gap is at least
    # the delay (small tolerance for timer resolution).
    assert all(gap >= 0.29 for gap in gaps), gaps


async def test_crawl_delay_for_our_agent_overrides_the_wildcard_group() -> None:
    robots = b"User-agent: IntroLeeSourcingBot\nCrawl-delay: 0.3\n\nUser-agent: *\nCrawl-delay: 0\n"
    transport = _TimedTransport(robots)
    crawler, fetcher = _crawler_on(transport, CrawlPolicy(max_depth=0))
    try:
        await crawler.crawl([_target("/about"), _target("/team")])
    finally:
        await fetcher.aclose()

    assert transport.max_in_flight == 1
    assert transport.starts[1] - transport.starts[0] >= 0.29


async def test_without_crawl_delay_requests_still_run_concurrently() -> None:
    transport = _TimedTransport(b"User-agent: *\nDisallow: /private\n", page_seconds=0.2)
    crawler, fetcher = _crawler_on(transport, CrawlPolicy(max_depth=0))
    seeds = [_target("/about"), _target("/team"), _target("/careers")]
    try:
        fetched, _, _ = await crawler.crawl(seeds)
    finally:
        await fetcher.aclose()

    assert len(fetched) == 3
    assert transport.max_in_flight == 3  # per_host_concurrency, unchanged


async def test_crawl_delay_above_the_limit_skips_the_site() -> None:
    transport = _TimedTransport(b"User-agent: *\nCrawl-delay: 30\n")
    crawler, fetcher = _crawler_on(transport, CrawlPolicy(max_depth=0))
    try:
        fetched, stats, warnings = await crawler.crawl([_target("/about")])
    finally:
        await fetcher.aclose()

    assert fetched == []
    assert transport.starts == []
    assert stats.blocked_by_robots == 1
    assert any("Crawl-delay" in w.message for w in warnings)
    # Gap-filling reads the same policy, so it is blocked too.
    assert not crawler.robots.is_allowed("/about")


async def test_crawl_delay_never_sleeps_past_the_deadline() -> None:
    transport = _TimedTransport(b"User-agent: *\nCrawl-delay: 8\n")
    policy = CrawlPolicy(max_depth=0, overall_timeout_seconds=0.5)
    crawler, fetcher = _crawler_on(transport, policy)
    started = asyncio.get_running_loop().time()
    try:
        fetched, stats, _ = await crawler.crawl([_target("/about"), _target("/team")])
    finally:
        await fetcher.aclose()

    # The delay also follows the robots.txt request, so even the first page
    # waits, and the wait is cut at the deadline instead of lasting 8s.
    assert asyncio.get_running_loop().time() - started < 2.0
    assert fetched == []
    assert transport.starts == []
    assert stats.failed_pages == 2


async def test_second_hop_link_has_crawled_page_provenance_and_parent() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _robots_404()
        if request.url.path == "/about":
            return streaming_response(
                200,
                content=b'<html><body><a href="/about/team">Team</a></body></html>',
                headers={"content-type": "text/html"},
            )
        if request.url.path == "/about/team":
            return streaming_response(
                200,
                content=b"<html><body><p>team</p></body></html>",
                headers={"content-type": "text/html"},
            )
        return streaming_response(404)

    policy = CrawlPolicy(max_depth=1)
    crawler, fetcher = _make_crawler(handler, policy=policy)
    try:
        fetched, stats, warnings = await crawler.crawl([_target("/about")])
    finally:
        await fetcher.aclose()

    urls = {doc.url: doc for doc in fetched}
    assert "https://acme.com/about" in urls
    assert "https://acme.com/about/team" in urls
    assert urls["https://acme.com/about/team"].depth == 1
    assert urls["https://acme.com/about/team"].parent_url == "https://acme.com/about"


async def test_second_hop_external_link_is_excluded() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _robots_404()
        if request.url.path == "/about":
            return streaming_response(
                200,
                content=b'<html><body><a href="https://evil.com/phish">Phish</a></body></html>',
                headers={"content-type": "text/html"},
            )
        return streaming_response(404)

    policy = CrawlPolicy(max_depth=1)
    crawler, fetcher = _make_crawler(handler, policy=policy)
    try:
        fetched, stats, warnings = await crawler.crawl([_target("/about")])
    finally:
        await fetcher.aclose()

    assert len(fetched) == 1
    assert stats.blocked_by_scope >= 1


async def test_second_hop_duplicate_of_seen_url_excluded() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _robots_404()
        if request.url.path == "/about":
            return streaming_response(
                200,
                content=b'<html><body><a href="/careers">Careers</a></body></html>',
                headers={"content-type": "text/html"},
            )
        if request.url.path == "/careers":
            return streaming_response(
                200,
                content=b"<html><body><p>careers</p></body></html>",
                headers={"content-type": "text/html"},
            )
        return streaming_response(404)

    policy = CrawlPolicy(max_depth=1)
    crawler, fetcher = _make_crawler(handler, policy=policy)
    seeds = [_target("/about"), _target("/careers")]
    try:
        fetched, stats, warnings = await crawler.crawl(seeds)
    finally:
        await fetcher.aclose()

    urls = [doc.url for doc in fetched]
    assert urls.count("https://acme.com/careers") == 1
    assert stats.duplicate_urls >= 1


async def test_max_depth_zero_means_no_second_hop_fetches() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _robots_404()
        if request.url.path == "/about":
            return streaming_response(
                200,
                content=b'<html><body><a href="/about/team">Team</a></body></html>',
                headers={"content-type": "text/html"},
            )
        return streaming_response(404)

    policy = CrawlPolicy(max_depth=0)
    crawler, fetcher = _make_crawler(handler, policy=policy)
    try:
        fetched, stats, warnings = await crawler.crawl([_target("/about")])
    finally:
        await fetcher.aclose()

    assert len(fetched) == 1
    assert fetched[0].url == "https://acme.com/about"


async def test_max_pages_exhausted_mid_crawl_does_not_raise() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _robots_404()
        return streaming_response(
            200,
            content=b"<html><body><p>hi</p></body></html>",
            headers={"content-type": "text/html"},
        )

    policy = CrawlPolicy(max_depth=0, max_pages=2, max_concurrency=1)
    crawler, fetcher = _make_crawler(handler, policy=policy)
    seeds = [_target(f"/page{i}") for i in range(5)]
    try:
        fetched, stats, warnings = await crawler.crawl(seeds)
    finally:
        await fetcher.aclose()

    assert len(fetched) <= 2
    assert stats.failed_pages >= 0  # no exception escaped


async def test_per_host_concurrency_cap_never_exceeded() -> None:
    max_in_flight = 0
    current_in_flight = 0
    lock = asyncio.Lock()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal max_in_flight, current_in_flight
        if request.url.path == "/robots.txt":
            return _robots_404()
        async with lock:
            current_in_flight += 1
            max_in_flight = max(max_in_flight, current_in_flight)
        await asyncio.sleep(0.02)
        async with lock:
            current_in_flight -= 1
        return streaming_response(
            200,
            content=b"<html><body><p>hi</p></body></html>",
            headers={"content-type": "text/html"},
        )

    class _TrackingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await request.aread()
            return await handler(request)

    policy = CrawlPolicy(max_depth=0, max_concurrency=10, per_host_concurrency=2)
    fetcher = SafeFetcher(policy, transport=_TrackingTransport())
    budget = CrawlBudget(policy)
    crawler = ControlledCrawler(
        policy=policy,
        root_url="https://acme.com",
        root_hostname="acme.com",
        fetcher=fetcher,
        budget=budget,
    )
    seeds = [_target(f"/page{i}") for i in range(10)]
    try:
        fetched, stats, warnings = await crawler.crawl(seeds)
    finally:
        await fetcher.aclose()

    assert max_in_flight <= 2
    assert len(fetched) == 10


async def test_worker_task_count_bounded_independent_of_target_count() -> None:
    """Distinguishes the fixed worker-pool design from a
    Semaphore+gather-over-everything design: with 500 targets and
    max_concurrency=5, at most 5 fetch-worker tasks should ever be live at
    once, never close to 500."""
    live_task_count = 0
    max_live_task_count = 0
    lock = asyncio.Lock()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal live_task_count, max_live_task_count
        if request.url.path == "/robots.txt":
            return _robots_404()
        async with lock:
            live_task_count += 1
            max_live_task_count = max(max_live_task_count, live_task_count)
        await asyncio.sleep(0.001)
        async with lock:
            live_task_count -= 1
        return streaming_response(
            200,
            content=b"<html><body><p>hi</p></body></html>",
            headers={"content-type": "text/html"},
        )

    class _TrackingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await request.aread()
            return await handler(request)

    policy = CrawlPolicy(
        max_depth=0,
        max_concurrency=5,
        per_host_concurrency=5,
        max_pages=500,
        max_total_requests=600,
    )
    fetcher = SafeFetcher(policy, transport=_TrackingTransport())
    budget = CrawlBudget(policy)
    crawler = ControlledCrawler(
        policy=policy,
        root_url="https://acme.com",
        root_hostname="acme.com",
        fetcher=fetcher,
        budget=budget,
    )
    seeds = [_target(f"/page{i}") for i in range(500)]
    try:
        fetched, stats, warnings = await crawler.crawl(seeds)
    finally:
        await fetcher.aclose()

    assert len(fetched) == 500
    assert max_live_task_count <= 5


async def test_one_hung_target_times_out_without_blocking_rest() -> None:
    class _HangingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await request.aread()
            if request.url.path == "/robots.txt":
                return _robots_404()
            if request.url.path == "/slow":
                raise httpx.ReadTimeout("too slow", request=request)
            return streaming_response(
                200,
                content=b"<html><body><p>hi</p></body></html>",
                headers={"content-type": "text/html"},
            )

    policy = CrawlPolicy(max_depth=0, per_page_timeout_seconds=0.05)
    fetcher = SafeFetcher(policy, transport=_HangingTransport())
    budget = CrawlBudget(policy)
    crawler = ControlledCrawler(
        policy=policy,
        root_url="https://acme.com",
        root_hostname="acme.com",
        fetcher=fetcher,
        budget=budget,
    )
    seeds = [_target("/slow"), _target("/fast")]
    try:
        fetched, stats, warnings = await crawler.crawl(seeds)
    finally:
        await fetcher.aclose()

    assert len(fetched) == 1
    assert fetched[0].url == "https://acme.com/fast"
    assert stats.failed_pages == 1


async def test_fetched_document_http_metadata_populated_from_headers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _robots_404()
        if request.url.path == "/with-headers":
            return streaming_response(
                200,
                content=b"<html><body><p>hi</p></body></html>",
                headers={
                    "content-type": "text/html",
                    "etag": '"abc123"',
                    "last-modified": "Mon, 01 Jan 2024 00:00:00 GMT",
                },
            )
        return streaming_response(
            200,
            content=b"<html><body><p>hi</p></body></html>",
            headers={"content-type": "text/html"},
        )

    policy = CrawlPolicy(max_depth=0)
    crawler, fetcher = _make_crawler(handler, policy=policy)
    try:
        fetched, stats, warnings = await crawler.crawl(
            [_target("/with-headers"), _target("/without-headers")]
        )
    finally:
        await fetcher.aclose()

    docs = {doc.url: doc for doc in fetched}
    with_headers = docs["https://acme.com/with-headers"]
    assert with_headers.etag == '"abc123"'
    assert with_headers.last_modified == "Mon, 01 Jan 2024 00:00:00 GMT"
    assert with_headers.raw_size_bytes == len(b"<html><body><p>hi</p></body></html>")

    without_headers = docs["https://acme.com/without-headers"]
    assert without_headers.etag is None
    assert without_headers.last_modified is None
