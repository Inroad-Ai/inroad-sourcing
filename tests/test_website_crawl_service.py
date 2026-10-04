"""app/services/website_crawl.py: end-to-end CrawlPlanner -> ControlledCrawler
-> ContentCleaner orchestration, using a constructed WebsiteDiscoveryResult
fixture (not real discovery). Covers duplicate-content provenance
preservation, non-fatal full-block scenarios, and resource cleanup."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from app.domain.website_crawl import CrawlPolicy
from app.domain.website_discovery import (
    DiscoveredPage,
    DiscoverySource,
    DiscoveryStats,
    PageType,
    SiteScope,
    WebsiteDiscoveryResult,
)
from app.services.website_crawl import WebsiteCrawlService
from tests.mock_transport import StreamingMockTransport, streaming_response

pytestmark = pytest.mark.asyncio


def _page(path: str, page_type: PageType, *, priority: int = 90) -> DiscoveredPage:
    url = f"https://acme.com{path}"
    return DiscoveredPage(
        url=url,
        normalized_url=url,
        page_type=page_type,
        priority=priority,
        discovered_via=DiscoverySource.HOMEPAGE,
        scope=SiteScope.ROOT_SITE,
    )


def _discovery(pages: list[DiscoveredPage]) -> WebsiteDiscoveryResult:
    return WebsiteDiscoveryResult(
        domain="acme.com",
        root_url="https://acme.com",
        pages=pages,
        discovered_at=datetime.now(UTC),
        stats=DiscoveryStats(),
        warnings=[],
    )


def _robots_404() -> httpx.Response:
    return streaming_response(404)


async def test_end_to_end_crawl_produces_populated_result() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _robots_404()
        content = f"<html><body><p>{request.url.path}</p></body></html>".encode()
        return streaming_response(200, content=content, headers={"content-type": "text/html"})

    discovery = _discovery([_page("/about", PageType.ABOUT), _page("/careers", PageType.CAREERS)])
    service = WebsiteCrawlService(
        policy=CrawlPolicy(max_depth=0), transport=StreamingMockTransport(handler)
    )
    result = await service.crawl(discovery)

    assert len(result.documents) == 2
    assert result.completed_at >= result.started_at
    assert result.stats.fetched_pages == 2


async def test_duplicate_content_preserves_alias_provenance() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _robots_404()
        return streaming_response(
            200,
            content=b"<html><body><p>identical content</p></body></html>",
            headers={"content-type": "text/html"},
        )

    discovery = _discovery([_page("/about", PageType.ABOUT), _page("/company", PageType.COMPANY)])
    service = WebsiteCrawlService(
        policy=CrawlPolicy(max_depth=0), transport=StreamingMockTransport(handler)
    )
    result = await service.crawl(discovery)

    assert len(result.documents) == 1
    survivor = result.documents[0]
    assert len(survivor.duplicate_of_urls) == 1
    assert survivor.duplicate_of_urls[0] in (
        "https://acme.com/about",
        "https://acme.com/company",
    )
    assert result.stats.duplicate_content == 1
    assert any(w.code.value == "duplicate_content" for w in result.warnings)


async def test_three_way_duplicate_survivor_has_both_aliases() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _robots_404()
        return streaming_response(
            200,
            content=b"<html><body><p>identical content</p></body></html>",
            headers={"content-type": "text/html"},
        )

    discovery = _discovery(
        [
            _page("/about", PageType.ABOUT),
            _page("/company", PageType.COMPANY),
            _page("/who-we-are", PageType.OTHER, priority=10),
        ]
    )
    service = WebsiteCrawlService(
        policy=CrawlPolicy(max_depth=0), transport=StreamingMockTransport(handler)
    )
    result = await service.crawl(discovery)

    assert len(result.documents) == 1
    assert len(result.documents[0].duplicate_of_urls) == 2


async def test_non_html_content_type_excluded_not_fatal() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _robots_404()
        return streaming_response(
            200, content=b"%PDF-1.4", headers={"content-type": "application/pdf"}
        )

    discovery = _discovery([_page("/about", PageType.ABOUT)])
    service = WebsiteCrawlService(
        policy=CrawlPolicy(max_depth=0), transport=StreamingMockTransport(handler)
    )
    result = await service.crawl(discovery)

    assert result.documents == []
    assert result.completed_at is not None


async def test_entire_site_blocked_by_robots_is_non_fatal() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return streaming_response(
                200, content=b"User-agent: *\nDisallow: /\n", headers={"content-type": "text/plain"}
            )
        return streaming_response(
            200,
            content=b"<html><body><p>hi</p></body></html>",
            headers={"content-type": "text/html"},
        )

    discovery = _discovery([_page("/about", PageType.ABOUT), _page("/careers", PageType.CAREERS)])
    service = WebsiteCrawlService(
        policy=CrawlPolicy(max_depth=0), transport=StreamingMockTransport(handler)
    )
    result = await service.crawl(discovery)

    assert result.documents == []
    assert result.stats.blocked_by_robots == 2
    assert result.completed_at is not None


async def test_fetcher_closed_even_when_crawler_raises(monkeypatch) -> None:
    from app.crawl.controlled_crawler import ControlledCrawler

    closed = False

    async def fake_aclose(self) -> None:
        nonlocal closed
        closed = True

    async def raising_crawl(self, seeds):
        raise RuntimeError("boom")

    monkeypatch.setattr("app.net.fetcher.SafeFetcher.aclose", fake_aclose)
    monkeypatch.setattr(ControlledCrawler, "crawl", raising_crawl)

    discovery = _discovery([_page("/about", PageType.ABOUT)])
    service = WebsiteCrawlService(policy=CrawlPolicy(max_depth=0))

    with pytest.raises(RuntimeError):
        await service.crawl(discovery)

    assert closed is True
