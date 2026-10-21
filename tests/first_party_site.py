"""A scripted company website for the first-party provider tests: exact
URL -> response routes, every request recorded, anything unrouted is 404.
Builds on the streaming mock transport, so SafeFetcher's real streaming,
size-limit, retry and redirect code runs."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx

from app.domain.website_discovery import (
    DiscoveredPage,
    DiscoverySource,
    DiscoveryStats,
    PageType,
    SiteScope,
    WebsiteDiscoveryResult,
)
from tests.mock_transport import StreamingMockTransport, streaming_response

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
ROOT = "https://acme.test"
HTML = {"content-type": "text/html; charset=utf-8"}
RSS = {"content-type": "application/rss+xml"}

Responder = Callable[[httpx.Request], httpx.Response]


@dataclass
class Site:
    routes: dict[str, Responder | list[Responder]] = field(default_factory=dict)
    hits: list[str] = field(default_factory=list)

    def html(
        self, url: str, body: str, status: int = 200, *, robots_tags: tuple[str, ...] = ()
    ) -> Site:
        headers = _with_robots(HTML, robots_tags)
        self.routes[url] = lambda _r: streaming_response(
            status, content=body.encode(), headers=headers
        )
        return self

    def feed(self, url: str, body: str, *, robots_tags: tuple[str, ...] = ()) -> Site:
        headers = _with_robots(RSS, robots_tags)
        self.routes[url] = lambda _r: streaming_response(
            200, content=body.encode(), headers=headers
        )
        return self

    def status(self, url: str, status: int, *, location: str | None = None) -> Site:
        headers = {"location": location} if location else {}
        self.routes[url] = lambda _r: streaming_response(status, headers=headers)
        return self

    def sequence(self, url: str, *responders: Responder) -> Site:
        """Successive responses for one URL (e.g. a 503 then a 200)."""
        self.routes[url] = list(responders)
        return self

    def robots(self, body: str = "User-agent: *\nAllow: /\n", status: int = 200) -> Site:
        self.routes[f"{ROOT}/robots.txt"] = lambda _r: streaming_response(
            status, content=body.encode(), headers={"content-type": "text/plain"}
        )
        return self

    def transport(self) -> StreamingMockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            self.hits.append(url)
            route = self.routes.get(url)
            if isinstance(route, list):
                return (route.pop(0) if len(route) > 1 else route[0])(request)
            if route is None:
                return streaming_response(404)
            return route(request)

        return StreamingMockTransport(handle)


def _with_robots(base: dict[str, str], robots_tags: tuple[str, ...]) -> list[tuple[str, str]]:
    return [*base.items(), *(("x-robots-tag", value) for value in robots_tags)]


def page(
    *,
    title: str = "Acme news",
    body: str = "",
    head: str = "",
    published: str | None = None,
) -> str:
    meta = f'<meta property="article:published_time" content="{published}">' if published else ""
    return (
        f"<html><head><title>{title}</title>{meta}{head}"
        f'<meta property="og:site_name" content="Acme Inc."></head>'
        f"<body><article>{body}</article></body></html>"
    )


def rss(*items: tuple[str, str, datetime | None, str]) -> str:
    """items: (title, link, published, description)."""
    parts = []
    for title, link, published, description in items:
        date = f"<pubDate>{format_datetime(published)}</pubDate>" if published else ""
        parts.append(
            f"<item><title>{title}</title><link>{link}</link>{date}"
            f"<description>{description}</description></item>"
        )
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{"".join(parts)}</channel></rss>'


def days_ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


def discovery(
    *pages: tuple[str, PageType], root: str = ROOT, requests: int = 3
) -> WebsiteDiscoveryResult:
    return WebsiteDiscoveryResult(
        domain="acme.test",
        root_url=root,
        pages=[
            DiscoveredPage(
                url=url,
                normalized_url=url,
                page_type=page_type,
                priority=60,
                discovered_via=DiscoverySource.HOMEPAGE,
                scope=SiteScope.ROOT_SITE,
            )
            for url, page_type in pages
        ],
        discovered_at=NOW,
        stats=DiscoveryStats(requests_made=requests),
        warnings=[],
    )
