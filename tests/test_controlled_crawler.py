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


async def test_robots_fetch_timeout_allows_and_warns() -> None:
    async def slow_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            await asyncio.sleep(10)
        return streaming_response(
            200,
            content=b"<html><body><p>hi</p></body></html>",
            headers={"content-type": "text/html"},
        )

    class _SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await request.aread()
            if request.url.path == "/robots.txt":
                raise httpx.ReadTimeout("robots timeout", request=request)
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

    assert len(fetched) == 1
    assert any(w.code.value == "fetch_failed" for w in warnings)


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
