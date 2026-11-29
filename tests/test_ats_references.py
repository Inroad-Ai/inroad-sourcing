"""Board references are read off fetched HTML (never fetched), strongest
source wins, ordering is deterministic - and the crawl service wires it in."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx

from app.ats.references import boards_from_documents
from app.domain.job_board import BoardDiscoverySource, BoardRef, JobProvider
from app.domain.website_crawl import CrawlPolicy, FetchedDocument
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


def document(url: str, page_type: PageType, html: str, content_type="text/html") -> FetchedDocument:
    return FetchedDocument(
        url=url,
        final_url=url,
        normalized_url=url,
        status_code=200,
        content_type=content_type,
        raw_body=html.encode(),
        raw_size_bytes=len(html),
        etag=None,
        last_modified=None,
        fetched_at=datetime.now(UTC),
        depth=0,
        page_type=page_type,
        parent_url=None,
    )


def link(href: str) -> str:
    return f'<a href="{href}">x</a>'


def test_finds_boards_and_prefers_the_careers_page_as_source():
    home = document("https://acme.com/", PageType.HOME, link("https://jobs.lever.co/acme"))
    careers = document(
        "https://acme.com/careers",
        PageType.CAREERS,
        link("https://jobs.lever.co/acme") + link("https://boards.greenhouse.io/acme-gh"),
    )

    boards = boards_from_documents([home, careers])

    assert [(b.ref.provider, b.ref.token, b.source, b.discovered_from_url) for b in boards] == [
        (
            JobProvider.GREENHOUSE,
            "acme-gh",
            BoardDiscoverySource.CAREERS_PAGE_LINK,
            "https://acme.com/careers",
        ),
        (
            JobProvider.LEVER,
            "acme",
            BoardDiscoverySource.CAREERS_PAGE_LINK,
            "https://acme.com/careers",
        ),
    ]


def test_site_link_is_used_when_no_careers_page_links_the_board():
    home = document("https://acme.com/", PageType.HOME, link("https://jobs.ashbyhq.com/Acme"))
    (board,) = boards_from_documents([home])
    assert board.ref == BoardRef(JobProvider.ASHBY, "Acme")
    assert board.source is BoardDiscoverySource.SITE_LINK


def test_a_careers_page_listing_other_companies_jobs_names_no_board_of_its_own():
    page = "".join(link(f"https://jobs.ashbyhq.com/customer{n}/{n}") for n in range(6))
    careers = document("https://acme.com/jobs", PageType.JOBS, page)

    assert boards_from_documents([careers]) == []


def test_ignores_non_html_lookalike_hosts_and_unrelated_links():
    docs = [
        document("https://acme.com/a", PageType.CAREERS, link("https://evil-lever.co/acme")),
        document("https://acme.com/b", PageType.CAREERS, link("https://acme.com/team")),
        document(
            "https://acme.com/c.json",
            PageType.CAREERS,
            link("https://jobs.lever.co/acme"),
            content_type="application/json",
        ),
    ]
    assert boards_from_documents(docs) == []


def test_ordering_is_independent_of_input_order():
    a = document("https://acme.com/careers", PageType.CAREERS, link("https://jobs.lever.co/b"))
    b = document("https://acme.com/", PageType.HOME, link("https://boards.greenhouse.io/a"))
    assert boards_from_documents([a, b]) == boards_from_documents([b, a])


async def test_crawl_service_exposes_board_references_without_fetching_them():
    requested_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_hosts.append(request.url.host)
        if request.url.path == "/robots.txt":
            return streaming_response(404)
        body = f"<html><body>{link('https://boards.greenhouse.io/acme')}</body></html>"
        return streaming_response(200, content=body.encode(), headers={"content-type": "text/html"})

    discovery = WebsiteDiscoveryResult(
        domain="acme.com",
        root_url="https://acme.com",
        pages=[
            DiscoveredPage(
                url="https://acme.com/careers",
                normalized_url="https://acme.com/careers",
                page_type=PageType.CAREERS,
                priority=100,
                discovered_via=DiscoverySource.HOMEPAGE,
                scope=SiteScope.ROOT_SITE,
            )
        ],
        discovered_at=datetime.now(UTC),
        stats=DiscoveryStats(),
        warnings=[],
    )
    result = await WebsiteCrawlService(
        policy=CrawlPolicy(max_depth=1), transport=StreamingMockTransport(handler)
    ).crawl(discovery)

    assert [b.ref.token for b in result.board_references] == ["acme"]
    assert set(requested_hosts) == {"acme.com"}  # the ATS link was never followed


def _page(url: str, page_type: PageType) -> DiscoveredPage:
    return DiscoveredPage(
        url=url,
        normalized_url=url,
        page_type=page_type,
        priority=100,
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
