"""Which fetched pages may name a company's ATS board (see the policy in
app/ats/references.py), and the guarantees around it: malformed links never
break extraction, provenance is kept, third-party boards are not attributed."""

from __future__ import annotations

import httpx
import pytest

from app.ats.references import boards_from_documents
from app.domain.job_board import BoardDiscoverySource, BoardRef, JobProvider
from app.domain.website_crawl import CrawlPolicy
from app.domain.website_discovery import PageType
from app.services.website_crawl import WebsiteCrawlService
from tests.mock_transport import StreamingMockTransport, streaming_response
from tests.test_ats_references import _discovery, _page, document, link

THIRD_PARTY = link("https://jobs.lever.co/some-other-company")


@pytest.mark.parametrize(
    "page_type",
    [
        PageType.ABOUT,
        PageType.COMPANY,
        PageType.TEAM,
        PageType.LEADERSHIP,
        PageType.PEOPLE,
        PageType.PRODUCT,
        PageType.PRODUCTS,
        PageType.ENGINEERING,
        PageType.BLOG,
        PageType.NEWS,
        PageType.PRESS,
        PageType.CONTACT,
        PageType.CUSTOMERS,
        PageType.SECURITY,
        PageType.DOCS,
        PageType.OTHER,
    ],
)
def test_boards_linked_from_non_careers_pages_are_never_attributed(page_type):
    page = document("https://acme.com/somewhere", page_type, THIRD_PARTY)
    assert boards_from_documents([page]) == []


@pytest.mark.parametrize("page_type", [PageType.CAREERS, PageType.JOBS, PageType.JOB])
def test_careers_pages_give_the_strongest_source_with_provenance(page_type):
    url = "https://acme.com/careers/openings"
    (board,) = boards_from_documents([document(url, page_type, link("https://jobs.lever.co/acme"))])
    assert board.ref == BoardRef(JobProvider.LEVER, "acme")
    assert board.source is BoardDiscoverySource.CAREERS_PAGE_LINK
    assert board.discovered_from_url == url


def test_the_home_page_gives_the_weaker_site_link_source():
    home = document("https://acme.com/", PageType.HOME, link("https://boards.greenhouse.io/acme"))
    (board,) = boards_from_documents([home])
    assert board.source is BoardDiscoverySource.SITE_LINK
    assert board.discovered_from_url == "https://acme.com/"


def test_a_third_party_board_on_a_blog_is_ignored_even_beside_the_real_one():
    own = document("https://acme.com/careers", PageType.CAREERS, link("https://jobs.lever.co/acme"))
    blog = document("https://acme.com/blog/we-use-lever", PageType.BLOG, THIRD_PARTY)
    customers = document("https://acme.com/customers", PageType.CUSTOMERS, THIRD_PARTY)

    boards = boards_from_documents([blog, own, customers])

    assert [b.ref.token for b in boards] == ["acme"]
    assert boards[0].discovered_from_url == "https://acme.com/careers"


def test_a_board_linked_from_both_keeps_the_careers_page_as_its_source():
    home = document("https://acme.com/", PageType.HOME, link("https://jobs.lever.co/acme"))
    careers = document("https://acme.com/jobs", PageType.JOBS, link("https://jobs.lever.co/acme"))
    for order in ([home, careers], [careers, home]):
        (board,) = boards_from_documents(order)
        assert board.source is BoardDiscoverySource.CAREERS_PAGE_LINK
        assert board.discovered_from_url == "https://acme.com/jobs"


def test_malformed_links_are_skipped_and_the_valid_board_is_still_found():
    html = link("http://[::1") + link("https://[bad/x") + link("https://jobs.ashbyhq.com/Acme-Inc")
    (board,) = boards_from_documents([document("https://acme.com/careers", PageType.CAREERS, html)])
    assert board.ref == BoardRef(JobProvider.ASHBY, "Acme-Inc")


async def test_a_malformed_href_never_fails_a_successful_crawl():
    """The crawler never link-parses pages at max depth, so before the fix the
    reference scan was the only thing that could raise here."""
    body = f"<html><body>{link('http://[::1')}{link('https://jobs.lever.co/acme')}</body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return streaming_response(404)
        return streaming_response(200, content=body.encode(), headers={"content-type": "text/html"})

    discovery = _discovery([_page("https://acme.com/", PageType.HOME)])
    result = await WebsiteCrawlService(
        policy=CrawlPolicy(max_depth=0), transport=StreamingMockTransport(handler)
    ).crawl(discovery)

    assert len(result.documents) == 1
    assert [b.ref.token for b in result.board_references] == ["acme"]


@pytest.mark.parametrize(
    ("html", "ref"),
    [
        (
            '<script>window.leverJobsOptions = {accountName: "acme-embed"};</script>',
            BoardRef(provider=JobProvider.LEVER, token="acme-embed"),
        ),
        (
            "<script>fetch('https://boards-api.greenhouse.io/v1/boards/acmegh/jobs')</script>",
            BoardRef(provider=JobProvider.GREENHOUSE, token="acmegh"),
        ),
        (
            '<iframe src="https://jobs.ashbyhq.com/acme-ashby/embed"></iframe>',
            BoardRef(provider=JobProvider.ASHBY, token="acme-ashby"),
        ),
        (
            # Next.js script data, as linear.app/careers renders its roles.
            '<script>self.__next_f.push([1,"{\\"href\\":\\"https://jobs.ashbyhq.com/Acme/'
            '069c4628\\"}"])</script>',
            BoardRef(provider=JobProvider.ASHBY, token="Acme"),
        ),
        (
            '<script>{"url":"https:\\/\\/job-boards.greenhouse.io\\/acmegh\\/jobs\\/1"}</script>',
            BoardRef(provider=JobProvider.GREENHOUSE, token="acmegh"),
        ),
    ],
)
def test_a_careers_page_that_embeds_its_board_is_read_like_discovery_does(html, ref):
    page = document("https://acme.com/careers", PageType.CAREERS, html)

    (board,) = boards_from_documents([page])

    assert board.ref == ref
    assert board.source is BoardDiscoverySource.CAREERS_PAGE_LINK
