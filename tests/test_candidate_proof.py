"""The readings candidate proof relies on: what a board page says about its
owner, which boards a company page links or embeds, which sites a posting
links, what a posting says about visas, countries, and the page reader's
robots.txt handling. Board and page formats are the ones seen on real boards
on 2026-10-31 (Ashby publicWebsite, Greenhouse boardConfiguration.logo,
Lever main-header-logo, Lever's embed script)."""

from __future__ import annotations

import httpx
import pytest

from app.ats.normalize import build_job, description_links
from app.discovery.board_identity import (
    board_page_url,
    declared_site,
    own_board_refs,
    posting_link_domains,
    site_board_refs,
)
from app.discovery.visa_statement import Statement, relocation_support, visa_sponsorship
from app.domain.job_board import DEFAULT_JOB_BOARD_POLICY, BoardRef, JobProvider
from app.net.fetcher import SafeFetcher
from app.services.candidate_proof import PageReader
from app.utils.countries import country_code
from tests.mock_transport import StreamingMockTransport, streaming_response


def test_a_board_page_names_its_owner():
    assert (
        declared_site(JobProvider.ASHBY, '{"publicWebsite":"https://www.easygenerator.com/"}')
        == "easygenerator.com"
    )
    greenhouse = '"boardConfiguration":{"job_board_id":1,"logo":{"href":"https://gomotive.com/careers","url":"x"}}'
    assert declared_site(JobProvider.GREENHOUSE, greenhouse) == "gomotive.com"
    lever = '<a class="main-header-logo" href="https://www.truv.com"><img></a>'
    assert declared_site(JobProvider.LEVER, lever) == "truv.com"


def test_a_board_page_linking_only_to_itself_names_no_one():
    lever = '<a class="main-header-logo" href="https://jobs.lever.co/skyways"><img></a>'
    assert declared_site(JobProvider.LEVER, lever) is None
    assert declared_site(JobProvider.LEVER, "<html></html>") is None


def test_company_pages_link_or_embed_their_boards():
    page = (
        '<a href="https://jobs.lever.co/virtualitics">Jobs</a>'
        '<script src="https://boards.greenhouse.io/embed/job_board/js?for=acme"></script>'
        "<script>window.leverJobsOptions = {accountName: 'anavationllc'};</script>"
        '<script>fetch("https://boards-api.greenhouse.io/v1/boards/gomotive/jobs")</script>'
    )
    tokens = {(r.provider, r.token) for r in site_board_refs(page, "https://example.com/")}
    assert tokens >= {
        (JobProvider.LEVER, "virtualitics"),
        (JobProvider.LEVER, "anavationllc"),
        (JobProvider.GREENHOUSE, "gomotive"),
    }


def test_a_page_listing_many_companies_boards_proves_none_of_them():
    # getcargo.ai/jobs, 2026-11-29: customers' jobs, 340 boards, all recorded as Cargo's.
    page = "".join(f'<a href="https://jobs.ashbyhq.com/customer{n}/job">x</a>' for n in range(5))
    assert len(site_board_refs(page, "https://acme.com/jobs")) == 5
    assert own_board_refs(page, "https://acme.com/jobs") == set()


def test_a_company_with_a_few_boards_keeps_them():
    page = "".join(f'<a href="https://jobs.lever.co/acme-{n}">x</a>' for n in range(4))
    assert len(own_board_refs(page, "https://acme.com/careers")) == 4


def test_a_posting_proves_only_a_site_whose_name_matches():
    links = description_links(
        [
            '<a href="https://coda.co/about">us</a> <a href="https://coda.co/">home</a>'
            '<a href="https://www.giftcloud.com/">partner</a><a href="https://linkedin.com/x">in</a>'
        ]
    )
    assert posting_link_domains(links, "Coda") == ["coda.co"]
    assert posting_link_domains(links, "Skyways") == []


def test_board_pages_are_only_read_for_providers_with_one():
    assert board_page_url(BoardRef(JobProvider.LEVER, "x", "eu")) == "https://jobs.eu.lever.co/x"
    assert board_page_url(BoardRef(JobProvider.WORKABLE, "x")) is None


@pytest.mark.parametrize(
    ("text", "visa", "relocation"),
    [
        ("We offer visa sponsorship and relocation assistance.", "offered", "offered"),
        ("Unfortunately we are unable to offer visa sponsorship.", "not_offered", "not_stated"),
        ("Visa sponsorship is not available for this role.", "not_offered", "not_stated"),
        ("We do not sponsor work visas.", "not_offered", "not_stated"),
        ("We offer relocation support but not visa sponsorship.", "not_offered", "offered"),
        ("A great team in Berlin.", "not_stated", "not_stated"),
        (None, "not_stated", "not_stated"),
    ],
)
def test_visa_and_relocation_statements(text, visa, relocation):
    assert visa_sponsorship(text) is Statement(visa)
    assert relocation_support(text) is Statement(relocation)


def test_countries_from_codes_names_and_locations():
    assert country_code("PK") == "PK"
    assert country_code("Lahore, Pakistan") == "PK"
    assert country_code("United Arab Emirates") == "AE"
    assert country_code("Remote - UK") == "GB"
    assert country_code("Atlanta, Georgia") is None  # a US state, not the country
    assert country_code("Hyderabad") is None  # India or Pakistan: not guessed
    assert country_code("Amsterdam") == "NL"  # a hub city that names one country
    assert country_code("Remote - Islamabad & Lahore") == "PK"
    assert country_code("Canada - Remote; Canada - Vancouver") == "CA"


def test_a_job_takes_the_board_country_else_the_location_one():
    lever = build_job(
        external_id="1",
        title="Engineer",
        source_url="https://x/1",
        locations=["Remote"],
        country="US",
    )
    greenhouse = build_job(
        external_id="2", title="Engineer", source_url="https://x/2", locations=["Karachi, Pakistan"]
    )
    assert (lever.country, greenhouse.country) == ("US", "PK")


class _Site:
    def __init__(self, routes):
        self.routes = routes
        self.requested: list[str] = []
        self.transport = StreamingMockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requested.append(url)
        status, body = self.routes.get(url, (404, ""))
        return streaming_response(
            status, content=body.encode(), headers={"content-type": "text/html"}
        )


async def test_site_pages_follow_the_home_pages_careers_link_and_respect_robots():
    site = _Site(
        {
            "https://acme.com/robots.txt": (200, "User-agent: *\nDisallow: /private"),
            "https://acme.com/": (200, '<a href="/join-us">Join us</a>'),
            "https://acme.com/join-us": (200, '<a href="https://jobs.lever.co/acme">Jobs</a>'),
        }
    )
    fetcher = SafeFetcher(DEFAULT_JOB_BOARD_POLICY, transport=site.transport)
    pages = await PageReader(fetcher, DEFAULT_JOB_BOARD_POLICY).site_pages("acme.com")
    await fetcher.aclose()
    assert [(url, careers) for url, _, careers in pages] == [
        ("https://acme.com/", False),
        ("https://acme.com/join-us", True),
    ]

    blocked = _Site(
        {
            "https://acme.com/robots.txt": (200, "User-agent: *\nDisallow: /"),
            "https://acme.com/": (200, "home"),
        }
    )
    fetcher = SafeFetcher(DEFAULT_JOB_BOARD_POLICY, transport=blocked.transport)
    assert await PageReader(fetcher, DEFAULT_JOB_BOARD_POLICY).site_pages("acme.com") == []
    await fetcher.aclose()
    assert blocked.requested == ["https://acme.com/robots.txt"]


async def test_a_refused_robots_txt_does_not_block_reading():
    # RFC 9309: a 4xx robots.txt means no rules.
    site = _Site({"https://acme.com/robots.txt": (403, ""), "https://acme.com/": (200, "home")})
    fetcher = SafeFetcher(DEFAULT_JOB_BOARD_POLICY, transport=site.transport)
    pages = await PageReader(fetcher, DEFAULT_JOB_BOARD_POLICY).site_pages("acme.com")
    await fetcher.aclose()
    assert [url for url, _, _ in pages] == ["https://acme.com/"]


async def _reachable(routes, domain="acme.com"):
    site = _Site({"https://acme.com/robots.txt": (404, ""), **routes})
    fetcher = SafeFetcher(DEFAULT_JOB_BOARD_POLICY, transport=site.transport)
    try:
        return await PageReader(fetcher, DEFAULT_JOB_BOARD_POLICY).check_domain_reachable(domain)
    finally:
        await fetcher.aclose()


async def test_a_home_page_that_answers_passes_the_domain_check():
    assert await _reachable({"https://acme.com/": (200, "<p>Acme builds robots.</p>")})


async def test_the_domain_check_fails_on_an_error_status():
    assert not await _reachable({"https://acme.com/": (404, "not found")})
    assert not await _reachable({"https://acme.com/": (503, "down")})


@pytest.mark.parametrize(
    "phrase", ["This domain is for sale", "Buy this domain", "Parked by Acme", "Domain Parking"]
)
async def test_the_domain_check_fails_on_a_parked_page(phrase):
    assert not await _reachable({"https://acme.com/": (200, f"<html><h1>{phrase}</h1></html>")})


async def test_the_domain_check_fails_when_the_fetch_errors():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    fetcher = SafeFetcher(DEFAULT_JOB_BOARD_POLICY, transport=StreamingMockTransport(refuse))
    reader = PageReader(fetcher, DEFAULT_JOB_BOARD_POLICY)
    assert not await reader.check_domain_reachable("acme.com")
    await fetcher.aclose()


async def test_the_domain_check_respects_robots_and_stays_on_the_domain():
    blocked = _Site(
        {
            "https://acme.com/robots.txt": (200, "User-agent: *\nDisallow: /"),
            "https://acme.com/": (200, "home"),
        }
    )
    fetcher = SafeFetcher(DEFAULT_JOB_BOARD_POLICY, transport=blocked.transport)
    assert not await PageReader(fetcher, DEFAULT_JOB_BOARD_POLICY).check_domain_reachable(
        "acme.com"
    )
    await fetcher.aclose()
    assert blocked.requested == ["https://acme.com/robots.txt"]

    def redirect(request: httpx.Request) -> httpx.Response:
        return streaming_response(302, headers={"location": "https://other.example/"})

    fetcher = SafeFetcher(DEFAULT_JOB_BOARD_POLICY, transport=StreamingMockTransport(redirect))
    assert not await PageReader(fetcher, DEFAULT_JOB_BOARD_POLICY).check_domain_reachable(
        "acme.com"
    )
    await fetcher.aclose()
