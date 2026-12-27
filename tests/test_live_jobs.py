"""Free live job searches: what is asked for whom, how the answers are read,
and that a failing source never costs a run anything. Bodies are cut from
real answers of 2026-12-27; no network."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.discovery import live_jobs
from app.discovery.visa_statement import Statement, visa_sponsorship
from app.domain.company_discovery import DiscoveryRequest, Resolution
from app.domain.job_board import DEFAULT_JOB_BOARD_POLICY, WorkplaceType
from app.net.fetcher import SafeFetcher
from app.services.live_job_search import LiveJobSearch
from tests.mock_transport import StreamingMockTransport, streaming_response


def _workable(job_id="1", title="Accountant", company="Acme", website="http://acme.com", **extra):
    return {
        "id": job_id,
        "title": title,
        "state": "published",
        "description": "<p>Keep the books.</p>",
        "requirementsSection": "<p>IFRS</p>",
        "url": f"https://jobs.workable.com/view/{job_id}",
        "location": {"city": "London", "subregion": "England", "countryName": "United Kingdom"},
        "created": "2026-12-23T14:26:36.189Z",
        "company": {"title": company, "website": website},
        "workplace": "hybrid",
        **extra,
    }


def _vacancy(ref, title, employer="Leeds Hospitals", host="beta.jobs.nhs.uk"):
    return (
        f"<vacancyDetails><id>1</id><reference>{ref}</reference><title>{title}</title>"
        f"<description>Short...</description><employer>{employer}</employer>"
        f"<postDate>2026-12-22T16:10:44.885848950</postDate>"
        f"<url>https://{host}/candidate/jobadvert/{ref}</url>"
        "<locations><location>Leeds, LS1 3EB</location></locations></vacancyDetails>"
    )


def _nhs(*vacancies):
    return f"<?xml version='1.0' encoding='UTF-8'?><nhsJobs>{''.join(vacancies)}</nhsJobs>".encode()


ADVERT = (
    "<html><p>Cookies on NHS Jobs</p><h2>Job summary</h2><p>Join our ICU. Applications from job "
    "seekers who require current Skilled worker sponsorship to work in the UK are welcome.</p>"
    '<a href="https://www.leedsth.nhs.uk/work" target="_blank" id="employer_website_url_link">'
    "site</a></html>"
)


def _params(url):
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def test_every_role_is_searched_in_the_city_before_the_country():
    request = DiscoveryRequest(
        roles=("Accountant", "Auditor"), locations=("London", "United Kingdom"), onsite=True
    )
    assert [_params(url) for url in live_jobs.workable_urls(request)] == [
        {"query": "Accountant", "location": "London, United Kingdom"},
        {"query": "Auditor", "location": "London, United Kingdom"},
        {"query": "Accountant", "location": "United Kingdom"},
        {"query": "Auditor", "location": "United Kingdom"},
    ]


def test_remote_asks_only_for_jobs_open_to_the_persons_country():
    request = DiscoveryRequest(roles=("Designer",), locations=("Karachi", "Pakistan"), remote=True)
    assert [_params(url) for url in live_jobs.workable_urls(request)] == [
        {"query": "Designer", "workplace": "remote", "location": "Pakistan"},
    ]
    unknown = DiscoveryRequest(roles=("Designer",), remote=True)
    assert [_params(url) for url in live_jobs.workable_urls(unknown)] == [
        {"query": "Designer", "workplace": "remote"}
    ]


def test_the_searches_of_one_run_are_capped():
    request = DiscoveryRequest(
        roles=("A1", "B1", "C1", "D1"), locations=("Lahore", "Pakistan"), remote=True, onsite=True
    )
    assert len(live_jobs.workable_urls(request)) == live_jobs.MAX_WORKABLE_SEARCHES


@pytest.mark.parametrize(
    ("request_fields", "asked"),
    [
        ({"locations": ("London", "United Kingdom"), "onsite": True}, True),
        ({"locations": ("Karachi", "Pakistan"), "relocation": True}, True),
        (
            {
                "locations": ("Karachi", "Pakistan"),
                "relocation": True,
                "relocation_places": ("UK",),
            },
            True,
        ),
        (
            {
                "locations": ("Karachi", "Pakistan"),
                "relocation": True,
                "relocation_places": ("Canada",),
            },
            False,
        ),
        ({"locations": ("Karachi", "Pakistan"), "onsite": True}, False),
        ({"locations": ("London", "United Kingdom"), "remote": True}, False),
    ],
)
def test_nhs_jobs_is_only_asked_for_work_in_the_uk(request_fields, asked):
    request = DiscoveryRequest(roles=("Nurse",), **request_fields)
    assert bool(live_jobs.nhs_urls(request)) is asked


def test_a_workable_job_carries_its_employers_own_site():
    [found] = live_jobs.parse_workable(json.dumps({"jobs": [_workable()]}).encode())
    assert (found.company, found.domain) == ("Acme", "acme.com")
    assert found.job.locations == ("London, England, United Kingdom",)
    assert (found.job.country, found.job.workplace_type) == ("GB", WorkplaceType.HYBRID)
    assert "Keep the books." in found.job.description_text
    assert "IFRS" in found.job.description_text


def test_workable_jobs_without_a_company_site_or_not_published_are_left_out():
    jobs = [
        _workable("1", website=""),
        _workable("2", website="https://www.linkedin.com/company/acme"),
        _workable("3", state="closed"),
        "not a job",
    ]
    assert live_jobs.parse_workable(json.dumps({"jobs": jobs}).encode()) == []


@pytest.mark.parametrize("body", [b"<html>", b"[]", b'{"jobs": 3}'])
def test_an_unexpected_body_is_an_error_not_an_empty_answer(body):
    with pytest.raises(live_jobs.LiveJobsParseError):
        live_jobs.parse_workable(body)
    with pytest.raises(live_jobs.LiveJobsParseError):
        live_jobs.parse_nhs(body)


def test_an_nhs_advert_gives_the_full_text_the_site_and_the_visa_line():
    [listed] = live_jobs.parse_nhs(_nhs(_vacancy("C1", "ICU Nurse")))
    assert (listed.company, listed.domain, listed.job.country) == ("Leeds Hospitals", None, "GB")
    read = live_jobs.with_nhs_advert(listed, ADVERT)
    assert read.domain == "leedsth.nhs.uk"
    assert read.job.description_text.startswith("Job summary")
    assert visa_sponsorship(read.job.description_text) is Statement.OFFERED
    assert live_jobs.with_nhs_advert(listed, "<html>no site</html>") is None


def test_an_nhs_listing_linking_elsewhere_is_never_opened():
    assert live_jobs.parse_nhs(_nhs(_vacancy("C1", "ICU Nurse", host="evil.example"))) == []


async def _search(handler, request):
    fetcher = SafeFetcher(DEFAULT_JOB_BOARD_POLICY, transport=StreamingMockTransport(handler))
    try:
        return await LiveJobSearch(fetcher, DEFAULT_JOB_BOARD_POLICY).search(request)
    finally:
        await fetcher.aclose()


UK_NURSE = DiscoveryRequest(
    roles=("ICU Nurse",), locations=("London", "United Kingdom"), onsite=True
)


async def test_each_employer_is_one_proven_candidate_with_its_closest_job_first():
    jobs = [
        _workable("1", "Practice Nurse", location={"city": "Bath", "countryName": "UK"}),
        _workable("2", "ICU Nurse"),
        _workable("3", "Sales Manager"),
        _workable("4", "Nurse", company="Zeta", website="https://zeta.org"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "jobs.workable.com":
            return streaming_response(
                200,
                content=json.dumps({"jobs": jobs}).encode(),
                headers={"content-type": "application/json"},
            )
        if request.url.path.startswith("/candidate/"):
            return streaming_response(
                200, content=ADVERT.encode(), headers={"content-type": "text/html"}
            )
        return streaming_response(
            200, content=_nhs(_vacancy("C1", "ICU Nurse"), _vacancy("C2", "Staff Nurse"))
        )

    found = await _search(handler, UK_NURSE)

    by_domain = {c.domain: c for c in found}
    assert set(by_domain) == {"acme.com", "zeta.org", "leedsth.nhs.uk"}
    acme = by_domain["acme.com"]
    assert acme.posting.title == "ICU Nurse"
    assert [job.title for job in acme.alternatives] == ["Practice Nurse"]  # never the sales job
    assert [job.title for job in by_domain["leedsth.nhs.uk"].alternatives] == ["Staff Nurse"]
    assert all(c.resolution is Resolution.BOARD_SITE_LINK for c in found)
    assert {(c.origin, c.verified_via) for c in found} == {("live_jobs", "ats_proof")}


async def test_a_second_page_is_read_and_jobs_out_of_reach_are_left_out():
    def job(job_id, country, site, title="Designer"):
        place = {"city": "", "subregion": "", "countryName": country}
        return _workable(job_id, title, website=site, location=place, workplace="remote")

    first = {
        "jobs": [job("1", "Pakistan", "https://one.org"), job("2", "Poland", "https://two.org")],
        "nextPageToken": "abc=/+",
    }
    second = {"jobs": [job("3", "Pakistan", "https://three.org")], "nextPageToken": "more"}
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = _params(str(request.url))
        asked.append(params.get("pageToken"))
        body = second if "pageToken" in params else first
        return streaming_response(
            200, content=json.dumps(body).encode(), headers={"content-type": "application/json"}
        )

    found = await _search(
        handler,
        DiscoveryRequest(roles=("Designer",), locations=("Karachi", "Pakistan"), remote=True),
    )

    assert [c.domain for c in found] == ["one.org", "three.org"]
    assert asked == [None, "abc=/+"]  # one page more, never a third


@pytest.mark.parametrize("body", [b"<html>", b"[]", b"{}", b'{"nextPageToken": 5}'])
def test_no_second_page_without_a_token(body):
    assert live_jobs.workable_next_page("https://x.example/?q=1", body) is None


async def test_someone_moving_has_every_advert_read_for_its_own_visa_line():
    refused = ADVERT.replace("Join our ICU.", "We are unable to offer sponsorship for this post.")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "jobs.workable.com":
            return streaming_response(
                200, content=b'{"jobs": []}', headers={"content-type": "application/json"}
            )
        if request.url.path.startswith("/candidate/"):
            page = refused if request.url.path.endswith("/C1") else ADVERT
            return streaming_response(
                200, content=page.encode(), headers={"content-type": "text/html"}
            )
        return streaming_response(
            200, content=_nhs(_vacancy("C1", "ICU Nurse"), _vacancy("C2", "Staff Nurse ICU"))
        )

    moving = DiscoveryRequest(
        roles=("ICU Nurse",),
        locations=("Karachi", "Pakistan"),
        relocation=True,
        relocation_places=("UK",),
    )
    [leeds] = await _search(handler, moving)
    assert leeds.posting.title == "Staff Nurse ICU"
    assert visa_sponsorship(leeds.posting.description_text) is Statement.OFFERED
    assert visa_sponsorship(leeds.alternatives[0].description_text) is Statement.NOT_OFFERED


async def test_one_source_failing_leaves_the_other():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "jobs.workable.com":
            return streaming_response(
                200,
                content=json.dumps({"jobs": [_workable("1", "ICU Nurse")]}).encode(),
                headers={"content-type": "application/json"},
            )
        return streaming_response(200, content=b"<html>maintenance")

    assert [c.domain for c in await _search(handler, UK_NURSE)] == ["acme.com"]


async def test_both_sources_down_is_no_jobs_not_an_error():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    assert await _search(refuse, UK_NURSE) == []
