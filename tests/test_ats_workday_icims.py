"""Workday and iCIMS: board detection, and both adapters end to end over a
mock transport. Payloads are shaped after live responses captured on
2026-11-05 (NVIDIA's Workday site, Rambus's iCIMS portal), trimmed and with
synthetic jobs. No live network."""

from __future__ import annotations

import asyncio
import dataclasses
import json

import httpx
import pytest

from app.ats.base import ScanContext
from app.ats.detector import detect_board
from app.ats.icims import IcimsAdapter, job_posting_ld, parse_listing
from app.ats.registry import default_adapters
from app.ats.workday import WorkdayAdapter
from app.domain.budget import JobBoardBudget
from app.domain.job_board import (
    DEFAULT_JOB_BOARD_POLICY,
    GLOBAL_REGION,
    BoardRef,
    EmploymentType,
    JobBoardPolicy,
    JobProvider,
    ScanOutcome,
    ScanReason,
    WorkplaceType,
)
from app.net.fetcher import SafeFetcher
from tests.ats_helpers import T0, VERIFIED, json_response, transport_for
from tests.mock_transport import StreamingMockTransport, streaming_response

WD = BoardRef(JobProvider.WORKDAY, "acme/AcmeCareers", "wd5")
WD_HOST = "acme.wd5.myworkdayjobs.com"
IC = BoardRef(JobProvider.ICIMS, "careers-acme")
IC_HOST = "careers-acme.icims.com"


# The listing tests below run without per-job detail reads, so each one
# tests exactly the listing; the detail tests at the end turn them on.
LISTING_ONLY = dataclasses.replace(DEFAULT_JOB_BOARD_POLICY, max_detail_reads_per_board=0)


class Run:
    def __init__(self, handler, policy: JobBoardPolicy = LISTING_ONLY) -> None:
        self.requests: list[httpx.Request] = []

        def recording(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        self.policy = policy
        self.fetcher = SafeFetcher(policy, transport=transport_for(recording))

    async def scan(self, adapter, ref: BoardRef, **context):
        ctx = ScanContext(self.fetcher, JobBoardBudget(self.policy), self.policy, **context)
        try:
            return await adapter.scan(ref, ctx, T0)
        finally:
            await self.fetcher.aclose()


# --- detection --------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
            ("nvidia", "NVIDIAExternalCareerSite", "wd5"),
        ),
        (
            "https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite",
            ("nvidia", "NVIDIAExternalCareerSite", "wd5"),
        ),
        (
            "https://acme.wd1.myworkdayjobs.com/External/job/US-CA/Engineer_R-123",
            ("acme", "External", "wd1"),
        ),
        (
            "https://acme.wd103.myworkdayjobs.com/wday/cxs/acme/Careers/jobs",
            ("acme", "Careers", "wd103"),
        ),
        ("https://ACME.WD5.myworkdayjobs.com/Careers", ("acme", "Careers", "wd5")),
    ],
)
def test_detects_workday_boards(url, expected):
    tenant, site, shard = expected
    assert detect_board(url) == BoardRef(JobProvider.WORKDAY, f"{tenant}/{site}", shard)


@pytest.mark.parametrize(
    "url",
    [
        "https://acme.wd5.myworkdayjobs.com/",  # no site
        "https://acme.wd5.myworkdayjobs.com/en-US",  # locale only
        "https://acme.prod.myworkdayjobs.com/Careers",  # not a wdN shard
        "https://myworkdayjobs.com/Careers",
        "https://a.b.wd5.myworkdayjobs.com/Careers",  # extra label
        "https://acme.wd5.myworkdayjobs.com/wday/cxs/other/Careers/jobs",  # tenant mismatch
        "https://acme.wd5.myworkdayjobs.com/login",  # Workday's own route
        "https://acme.wd5.myworkdayjobs.com/Care%2Fers",  # escaped slash in site
        "https://acme.wd5.myworkdayjobs.com:8443/Careers",
    ],
)
def test_rejects_non_board_workday_urls(url):
    assert detect_board(url) is None


@pytest.mark.parametrize(
    ("url", "token"),
    [
        ("https://careers-rambus.icims.com/jobs/search?ss=1", "careers-rambus"),
        ("https://careers-rambus.icims.com/jobs/23131/engineer/job?in_iframe=1", "careers-rambus"),
        ("https://Jobs-Acme.icims.com/", "jobs-acme"),
    ],
)
def test_detects_icims_portals(url, token):
    assert detect_board(url) == BoardRef(JobProvider.ICIMS, token, GLOBAL_REGION)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.icims.com/",
        "https://community.icims.com/articles/x",
        "https://developer-community.icims.com/search",
        "https://a.b.icims.com/jobs/search",
        "https://icims.com/jobs/search",
        "https://careers-acme.icims.com.evil.example/jobs",
    ],
)
def test_rejects_icims_own_sites(url):
    assert detect_board(url) is None


def test_registry_has_both_adapters():
    adapters = default_adapters()
    assert isinstance(adapters[JobProvider.WORKDAY], WorkdayAdapter)
    assert isinstance(adapters[JobProvider.ICIMS], IcimsAdapter)


# --- Workday ----------------------------------------------------------------


def wd_posting(req: str, title: str = "Engineer", **overrides) -> dict:
    entry = {
        "title": title,
        "externalPath": f"/job/US-CA-Santa-Clara/{title.replace(' ', '-')}_{req}",
        "locationsText": "US, CA, Santa Clara",
        "postedOn": "Posted Today",
        "bulletFields": [req],
    }
    entry.update(overrides)
    return entry


def wd_handler(postings: list[dict], *, page_total_after_first: int = 0):
    """Serves `postings` in the requested window. Like the live API, only
    the first page reports the total."""

    def handler(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)
        offset, limit = query["offset"], query["limit"]
        total = len(postings) if offset == 0 else page_total_after_first
        return json_response({"total": total, "jobPostings": postings[offset : offset + limit]})

    return handler


async def test_workday_posts_the_listing_query_and_normalizes():
    run = Run(wd_handler([wd_posting("JR1", "Backend Engineer"), wd_posting("JR2")]))
    result = await run.scan(WorkdayAdapter(VERIFIED), WD)

    assert result.outcome is ScanOutcome.COMPLETE
    assert result.seen_external_ids == {"JR1", "JR2"}
    first = next(j for j in result.jobs if j.external_id == "JR1")
    assert first.title == "Backend Engineer"
    assert first.locations == ("US, CA, Santa Clara",)
    assert first.country == "US"
    assert first.description_text is None
    assert first.source_url == (
        f"https://{WD_HOST}/AcmeCareers/job/US-CA-Santa-Clara/Backend-Engineer_JR1"
    )
    request = run.requests[0]
    assert request.method == "POST"
    assert request.url.host == WD_HOST
    assert request.url.path == "/wday/cxs/acme/AcmeCareers/jobs"
    assert request.headers["content-type"] == "application/json"
    body = json.loads(request.content)
    assert body == {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""}


async def test_workday_pages_by_20_and_reads_the_total_from_page_one_only():
    postings = [wd_posting(f"JR{i}") for i in range(45)]
    run = Run(wd_handler(postings))
    result = await run.scan(WorkdayAdapter(VERIFIED), WD)

    assert result.outcome is ScanOutcome.COMPLETE
    assert len(result.jobs) == 45
    offsets = [json.loads(r.content)["offset"] for r in run.requests]
    assert offsets == [0, 20, 40]
    assert all(json.loads(r.content)["limit"] == 20 for r in run.requests)


async def test_workday_page_limit_is_incomplete_never_complete():
    policy = dataclasses.replace(LISTING_ONLY, max_pages_per_board=2)
    run = Run(wd_handler([wd_posting(f"JR{i}") for i in range(100)]), policy)
    result = await run.scan(WorkdayAdapter(VERIFIED), WD)
    assert (result.outcome, result.reason) == (
        ScanOutcome.INCOMPLETE,
        ScanReason.PAGE_LIMIT_REACHED,
    )
    assert len(result.jobs) == 40  # still ingested


async def test_workday_defaults_are_incomplete_but_still_ingest():
    result = await Run(wd_handler([wd_posting("JR1")])).scan(WorkdayAdapter(), WD)
    assert result.outcome is ScanOutcome.INCOMPLETE
    assert result.reason is ScanReason.UNVERIFIED_PROVIDER_BEHAVIOR
    assert [j.external_id for j in result.jobs] == ["JR1"]


async def test_workday_id_survives_a_title_change_and_falls_back_to_bullets():
    renamed = wd_posting("JR1", "New Title")
    no_suffix = wd_posting("R-77", externalPath="/job/Remote/Engineer")
    unusable = wd_posting("x", externalPath="/job/Remote/Engineer", bulletFields=["not an id!"])
    result = await Run(wd_handler([renamed, no_suffix, unusable])).scan(
        WorkdayAdapter(VERIFIED), WD
    )
    assert result.seen_external_ids == {"JR1", "R-77"}
    assert result.reason is ScanReason.MISSING_IDENTIFIER  # never guessed


async def test_workday_location_counts_are_not_locations():
    posting = wd_posting("JR1", locationsText="3 Locations")
    result = await Run(wd_handler([posting])).scan(WorkdayAdapter(VERIFIED), WD)
    assert result.jobs[0].locations == ()
    assert result.jobs[0].country is None


async def test_workday_hostile_external_path_is_dropped_not_linked():
    posting = wd_posting("JR1", externalPath="//evil.example/x_JR1")
    result = await Run(wd_handler([posting])).scan(WorkdayAdapter(VERIFIED), WD)
    assert result.jobs == []
    assert result.stats.dropped_malformed == 1


async def test_workday_redirect_on_post_is_never_followed():
    def handler(request: httpx.Request) -> httpx.Response:
        return streaming_response(307, headers={"location": f"https://{WD_HOST}/elsewhere"})

    run = Run(handler)
    result = await run.scan(WorkdayAdapter(VERIFIED), WD)
    assert (result.outcome, result.reason) == (ScanOutcome.FAILED, ScanReason.REDIRECT_REJECTED)
    assert len(run.requests) == 1


@pytest.mark.parametrize(
    "ref",
    [
        BoardRef(JobProvider.WORKDAY, "acme/AcmeCareers", "global"),  # not a shard
        BoardRef(JobProvider.WORKDAY, "acme", "wd5"),  # no site
        BoardRef(JobProvider.WORKDAY, "acme/../x", "wd5"),
        BoardRef(JobProvider.WORKDAY, "evil.example/x", "wd5"),
    ],
)
async def test_workday_invalid_stored_ref_makes_no_request(ref):
    run = Run(lambda r: json_response({}))
    result = await run.scan(WorkdayAdapter(VERIFIED), ref)
    assert (result.outcome, result.reason) == (ScanOutcome.FAILED, ScanReason.UNSAFE_URL)
    assert run.requests == []


async def test_workday_400_and_bad_shape_fail_the_scan():
    bad = await Run(lambda r: streaming_response(400)).scan(WorkdayAdapter(VERIFIED), WD)
    assert (bad.outcome, bad.reason) == (ScanOutcome.FAILED, ScanReason.UNEXPECTED_STATUS)
    shape = await Run(lambda r: json_response({"x": 1})).scan(WorkdayAdapter(VERIFIED), WD)
    assert (shape.outcome, shape.reason) == (ScanOutcome.FAILED, ScanReason.MALFORMED_RESPONSE)


async def test_workday_concurrent_scans_keep_their_own_posting_urls():
    """One adapter instance is shared across boards: posting URLs must come
    from each scan's own board, never from another scan in flight."""
    adapter = WorkdayAdapter(VERIFIED)
    other = BoardRef(JobProvider.WORKDAY, "other/OtherSite", "wd1")

    async def scan(ref):
        return await Run(wd_handler([wd_posting("JR1")])).scan(adapter, ref)

    a, b = await asyncio.gather(scan(WD), scan(other))
    assert a.jobs[0].source_url.startswith(f"https://{WD_HOST}/AcmeCareers/")
    assert b.jobs[0].source_url.startswith("https://other.wd1.myworkdayjobs.com/OtherSite/")


# --- iCIMS ------------------------------------------------------------------


def ic_card(job_id: int, title: str = "Engineer", location: str = "US-CA-San Jose") -> str:
    slug = title.lower().replace(" ", "-")
    return f"""
<li class="iCIMS_JobCardItem">
<div class="row">
<div class="col-xs-6 header left">
<span class="sr-only field-label">Job Locations</span>
<span >
{location}</span>
</div>
<div class="col-xs-12 title">
<a href="https://{IC_HOST}/jobs/{job_id}/{slug}/job?in_iframe=1" class="iCIMS_Anchor"
 title="{job_id} - {title}">
<span class="sr-only field-label">Job Title</span>
<h3 >
{title}</h3>
</a>
</div>
<div class="col-xs-12 description">Acme is seeking to hire...</div>
<div class="col-xs-12 additionalFields">
<dl class="iCIMS_JobHeaderGroup">
<div class="iCIMS_JobHeaderTag">
<dt class="iCIMS_JobHeaderField">Job Category</dt>
<dd class="iCIMS_JobHeaderData"><span >
Engineering</span>
</dd>
</div>
</dl>
</div>
</div>
</li>"""


def ic_page(cards: list[str], *, has_next: bool) -> str:
    nxt = f'<link rel="next" href="https://{IC_HOST}/jobs/search?pr=1&amp;in_iframe=1" />'
    return (
        f"<html><head>{nxt if has_next else ''}</head><body>"
        f'<ul class="container-fluid iCIMS_JobsTable">{"".join(cards)}</ul></body></html>'
    )


def html_response(text: str, status: int = 200) -> httpx.Response:
    return streaming_response(
        status, content=text.encode(), headers={"content-type": "text/html; charset=utf-8"}
    )


def ic_handler(pages: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["pr"])
        return html_response(pages[page])

    return handler


async def test_icims_reads_every_page_until_there_is_no_next():
    pages = [
        ic_page([ic_card(1, "Backend Engineer"), ic_card(2)], has_next=True),
        ic_page([ic_card(3, "Designer", "IN-KA-Bengaluru")], has_next=False),
    ]
    run = Run(ic_handler(pages))
    result = await run.scan(IcimsAdapter(VERIFIED), IC)

    assert result.outcome is ScanOutcome.COMPLETE
    assert result.seen_external_ids == {"1", "2", "3"}
    first = next(j for j in result.jobs if j.external_id == "1")
    assert first.title == "Backend Engineer"
    assert first.locations == ("US-CA-San Jose",)
    assert first.department == "Engineering"
    assert first.country == "US"
    assert first.description_text is None
    assert first.source_url == f"https://{IC_HOST}/jobs/1/backend-engineer/job"
    assert next(j for j in result.jobs if j.external_id == "3").country == "IN"
    assert [r.url.params["pr"] for r in run.requests] == ["0", "1"]
    assert all(r.url.host == IC_HOST and r.method == "GET" for r in run.requests)
    assert all(r.url.params["in_iframe"] == "1" for r in run.requests)


async def test_icims_defaults_are_incomplete_but_still_ingest():
    result = await Run(ic_handler([ic_page([ic_card(1)], has_next=False)])).scan(IcimsAdapter(), IC)
    assert result.outcome is ScanOutcome.INCOMPLETE
    assert result.reason is ScanReason.UNVERIFIED_PROVIDER_BEHAVIOR
    assert len(result.jobs) == 1


def test_icims_parser_ignores_other_hosts_and_double_links():
    card = ic_card(5).replace("</li>", '<a href="/jobs/5/engineer/job">Apply</a></li>')
    foreign = '<a href="https://careers-evil.icims.com/jobs/9/x/job">x</a>'
    cards = parse_listing(ic_page([card], has_next=False) + foreign, IC_HOST)
    assert [c["id"] for c in cards] == ["5"]
    assert cards[0]["url"] == f"https://{IC_HOST}/jobs/5/engineer/job"


def test_icims_parser_falls_back_to_the_title_attribute():
    page = (
        '<div class="iCIMS_JobsTable"><a href="/jobs/7/data-engineer/job" '
        'title="7 - Data Engineer">View</a></div>'
    )
    assert parse_listing(page, IC_HOST)[0]["title"] == "Data Engineer"


async def test_icims_empty_portal_is_an_empty_listing():
    empty = ic_page([], has_next=False)
    verified = await Run(ic_handler([empty])).scan(IcimsAdapter(VERIFIED), IC)
    assert (verified.outcome, verified.jobs) == (ScanOutcome.COMPLETE, [])
    # With production defaults an empty board never proves its jobs closed.
    default = await Run(ic_handler([empty])).scan(IcimsAdapter(), IC)
    assert (default.outcome, default.jobs) == (ScanOutcome.INCOMPLETE, [])


async def test_icims_non_listing_page_is_malformed_not_empty():
    run = Run(lambda r: html_response("<html><body>Please sign in</body></html>"))
    result = await run.scan(IcimsAdapter(VERIFIED), IC)
    assert (result.outcome, result.reason) == (ScanOutcome.FAILED, ScanReason.MALFORMED_RESPONSE)


async def test_icims_next_page_that_repeats_stops_without_proving_the_end():
    same = ic_page([ic_card(1)], has_next=True)
    run = Run(lambda r: html_response(same))
    result = await run.scan(IcimsAdapter(VERIFIED), IC)
    assert len(run.requests) == 2
    assert result.outcome is ScanOutcome.INCOMPLETE


async def test_icims_later_page_failure_keeps_what_was_read():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["pr"] == "0":
            return html_response(ic_page([ic_card(1)], has_next=True))
        return streaming_response(503)

    result = await Run(handler).scan(IcimsAdapter(VERIFIED), IC)
    assert result.outcome is ScanOutcome.INCOMPLETE
    assert [j.external_id for j in result.jobs] == ["1"]


async def test_icims_redirect_to_another_portal_is_not_followed():
    run = Run(
        lambda r: streaming_response(
            301, headers={"location": "https://external-acme.icims.com/jobs/search"}
        )
    )
    result = await run.scan(IcimsAdapter(VERIFIED), IC)
    assert (result.outcome, result.reason) == (ScanOutcome.FAILED, ScanReason.REDIRECT_REJECTED)
    assert {r.url.host for r in run.requests} == {IC_HOST}


async def test_icims_links_in_the_page_are_never_fetched():
    hostile = '<a href="https://canary.attacker.example/jobs/1/x/job">x</a>'
    run = Run(lambda r: html_response(ic_page([ic_card(1) + hostile], has_next=False)))
    await run.scan(IcimsAdapter(VERIFIED), IC)
    assert {r.url.host for r in run.requests} == {IC_HOST}


@pytest.mark.parametrize("token", ["www", "community", "a.b", "-bad", "evil.example/x"])
async def test_icims_invalid_stored_ref_makes_no_request(token):
    run = Run(lambda r: html_response(""))
    result = await run.scan(IcimsAdapter(VERIFIED), BoardRef(JobProvider.ICIMS, token))
    assert (result.outcome, result.reason) == (ScanOutcome.FAILED, ScanReason.UNSAFE_URL)
    assert run.requests == []


# --- per-job detail reads -----------------------------------------------------

WITH_DETAILS = dataclasses.replace(DEFAULT_JOB_BOARD_POLICY, max_detail_reads_per_board=20)
DESCRIPTION = (
    "<p>Build the <b>Python</b> platform. Reports to the VP of Engineering.</p>"
    '<p><a href="https://acme.com/team">Meet the team</a></p>'
)


def wd_info(req: str, **overrides) -> dict:
    """Shaped after a live jobPostingInfo (Adobe, 2026-11-05)."""
    info = {
        "title": "Engineer",
        "jobDescription": DESCRIPTION,
        "startDate": "2026-11-04",
        "timeType": "Full time",
        "jobReqId": req,
        "jobRequisitionLocation": {
            "descriptor": "San Francisco",
            "country": {"descriptor": "United States of America", "alpha2Code": "US"},
        },
    }
    info.update(overrides)
    return {"jobPostingInfo": info, "hiringOrganization": {"name": "Acme"}}


def wd_site(postings: list[dict], details: dict | None = None):
    """The listing (POST) plus each posting's detail (GET on its path).
    `details` maps a req id to a response; missing ones get wd_info."""
    details = details or {}
    listing = wd_handler(postings)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return listing(request)
        req = request.url.path.rsplit("_", 1)[1]
        found = details.get(req)
        return found if isinstance(found, httpx.Response) else json_response(found or wd_info(req))

    return handler


def detail_requests(run: Run) -> list[httpx.Request]:
    return [r for r in run.requests if r.method == "GET" and "/job/" in r.url.path]


async def test_workday_detail_fills_description_date_type_and_country():
    posting = wd_posting("JR1", "Backend Engineer", locationsText="San Francisco")
    run = Run(wd_site([posting]), WITH_DETAILS)
    result = await run.scan(WorkdayAdapter(VERIFIED), WD)

    job = result.jobs[0]
    assert job.detail_skipped is False
    assert job.description_text is not None and "Python" in job.description_text
    assert job.posted_at is not None and job.posted_at.date().isoformat() == "2026-11-04"
    assert job.employment_type is EmploymentType.FULL_TIME
    assert job.country == "US"  # from the requisition, not the listing text
    assert job.links == ("https://acme.com/team",)
    (detail,) = detail_requests(run)
    assert detail.url.host == WD_HOST
    assert detail.url.path == (
        "/wday/cxs/acme/AcmeCareers/job/US-CA-Santa-Clara/Backend-Engineer_JR1"
    )
    assert result.stats.details_read == 1 and result.stats.details_failed == 0
    assert result.outcome is ScanOutcome.COMPLETE  # details never change the outcome


async def test_detail_reads_are_capped_per_board_and_the_rest_are_marked_skipped():
    postings = [wd_posting(f"JR{i}") for i in range(30)]
    policy = dataclasses.replace(WITH_DETAILS, max_detail_reads_per_board=5)
    run = Run(wd_site(postings), policy)
    result = await run.scan(WorkdayAdapter(VERIFIED), WD)

    assert len(detail_requests(run)) == 5
    read = [j for j in result.jobs if not j.detail_skipped]
    assert [j.external_id for j in read] == [f"JR{i}" for i in range(5)]  # listing order
    skipped = [j for j in result.jobs if j.detail_skipped]
    assert len(skipped) == 25 and all(j.description_text is None for j in skipped)


async def test_jobs_already_described_are_never_read_again():
    postings = [wd_posting("JR1"), wd_posting("JR2")]
    run = Run(wd_site(postings), WITH_DETAILS)
    result = await run.scan(WorkdayAdapter(VERIFIED), WD, described=frozenset({"JR1"}))

    assert [r.url.path.rsplit("_", 1)[1] for r in detail_requests(run)] == ["JR2"]
    by_id = {j.external_id: j for j in result.jobs}
    assert by_id["JR1"].detail_skipped is True  # stored text is kept
    assert by_id["JR2"].detail_skipped is False


async def test_prefer_reads_only_the_searched_roles():
    postings = [wd_posting("JR1", "Backend Engineer"), wd_posting("JR2", "Office Manager")]
    run = Run(wd_site(postings), WITH_DETAILS)
    await run.scan(WorkdayAdapter(VERIFIED), WD, prefer=lambda title: "Engineer" in title)
    assert [r.url.path.rsplit("_", 1)[1] for r in detail_requests(run)] == ["JR1"]


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(streaming_response(500), id="server-error"),
        pytest.param(json_response({"no": "info"}), id="wrong-shape"),
        pytest.param(
            streaming_response(
                200, content=b"not json", headers={"content-type": "application/json"}
            ),
            id="bad-json",
        ),
        pytest.param(
            streaming_response(307, headers={"location": "https://canary.attacker.example/steal"}),
            id="redirect-off-host",
        ),
    ],
)
async def test_a_failed_detail_read_never_fails_the_scan(response):
    run = Run(wd_site([wd_posting("JR1"), wd_posting("JR2")], {"JR1": response}), WITH_DETAILS)
    result = await run.scan(WorkdayAdapter(VERIFIED), WD)

    assert result.outcome is ScanOutcome.COMPLETE
    by_id = {j.external_id: j for j in result.jobs}
    assert by_id["JR1"].detail_skipped is True and by_id["JR1"].description_text is None
    assert by_id["JR2"].detail_skipped is False
    assert result.stats.details_failed == 1
    assert all(r.url.host == WD_HOST for r in run.requests)


async def test_detail_reads_have_their_own_allowance_and_never_starve_listings():
    """Listings keep max_total_requests to themselves: here it allows only
    the single listing page, and the detail reads still happen - up to the
    separate run-wide detail allowance."""
    postings = [wd_posting(f"JR{i}") for i in range(10)]
    policy = dataclasses.replace(WITH_DETAILS, max_total_requests=1, max_total_detail_requests=3)
    run = Run(wd_site(postings), policy)
    result = await run.scan(WorkdayAdapter(VERIFIED), WD)

    assert result.outcome is ScanOutcome.COMPLETE
    assert len(detail_requests(run)) == 3
    assert sum(not j.detail_skipped for j in result.jobs) == 3


async def test_no_detail_reads_when_the_deadline_is_too_close():
    policy = dataclasses.replace(
        WITH_DETAILS, overall_timeout_seconds=10.0, detail_min_remaining_seconds=15.0
    )
    run = Run(wd_site([wd_posting("JR1")]), policy)
    result = await run.scan(WorkdayAdapter(VERIFIED), WD)
    assert detail_requests(run) == []
    assert result.jobs[0].detail_skipped is True


async def test_detail_reads_are_concurrent_but_bounded():
    in_flight = peak = 0
    lock = asyncio.Lock()
    postings = [wd_posting(f"JR{i}") for i in range(12)]
    listing = wd_handler(postings)

    class SlowDetails(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            nonlocal in_flight, peak
            if request.method == "POST":
                return listing(request)
            async with lock:
                in_flight += 1
                peak = max(peak, in_flight)
            await asyncio.sleep(0.02)
            async with lock:
                in_flight -= 1
            return json_response(wd_info(request.url.path.rsplit("_", 1)[1]))

    policy = dataclasses.replace(WITH_DETAILS, detail_concurrency=3)
    fetcher = SafeFetcher(policy, transport=SlowDetails())
    try:
        ctx = ScanContext(fetcher, JobBoardBudget(policy), policy)
        result = await WorkdayAdapter(VERIFIED).scan(WD, ctx, T0)
    finally:
        await fetcher.aclose()
    assert sum(not j.detail_skipped for j in result.jobs) == 12
    assert 1 < peak <= 3


def ic_detail_page(posting: dict | list | None, extra_blocks: str = "") -> str:
    block = (
        f'<script type="application/ld+json">{json.dumps(posting)}</script>'
        if posting is not None
        else ""
    )
    return f"<html><head>{extra_blocks}{block}</head><body>job</body></html>"


def ic_posting_ld(**overrides) -> dict:
    """Shaped after a live JobPosting block (Rambus, 2026-11-05)."""
    ld = {
        "@context": "http://schema.org",
        "@type": "JobPosting",
        "title": "Engineer",
        "description": DESCRIPTION,
        "datePosted": "2026-11-03T05:00:00.000Z",
        "employmentType": "FULL_TIME",
        "jobLocation": [{"address": {"addressCountry": "DE", "addressLocality": "Berlin"}}],
    }
    ld.update(overrides)
    return ld


def ic_site(pages: list[str], details: dict | None = None):
    details = details or {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/jobs/search":
            return html_response(pages[int(request.url.params["pr"])])
        job_id = request.url.path.split("/")[2]
        found = details.get(job_id)
        if isinstance(found, httpx.Response):
            return found
        return html_response(ic_detail_page(found if found is not None else ic_posting_ld()))

    return handler


async def test_icims_detail_reads_the_job_posting_json_ld():
    page = ic_page([ic_card(1, "Backend Engineer")], has_next=False)
    run = Run(ic_site([page]), WITH_DETAILS)
    result = await run.scan(IcimsAdapter(VERIFIED), IC)

    job = result.jobs[0]
    assert job.detail_skipped is False
    assert "Python" in (job.description_text or "")
    assert job.posted_at is not None and job.posted_at.date().isoformat() == "2026-11-03"
    assert job.employment_type is EmploymentType.FULL_TIME
    assert job.country == "DE"  # the address beats the listing's "US-" prefix
    detail = next(r for r in run.requests if r.url.path != "/jobs/search")
    assert detail.url.host == IC_HOST
    assert detail.url.path == "/jobs/1/backend-engineer/job"
    assert detail.url.params["in_iframe"] == "1"


async def test_icims_remote_and_list_employment_types():
    ld = ic_posting_ld(jobLocationType="TELECOMMUTE", employmentType=["OTHER", "CONTRACTOR"])
    run = Run(ic_site([ic_page([ic_card(1)], has_next=False)], {"1": ld}), WITH_DETAILS)
    job = (await run.scan(IcimsAdapter(VERIFIED), IC)).jobs[0]
    assert job.workplace_type is WorkplaceType.REMOTE
    assert job.employment_type is EmploymentType.CONTRACT


async def test_icims_page_without_a_job_posting_is_a_failed_detail_not_a_failed_scan():
    no_ld = html_response(ic_detail_page(None))
    run = Run(ic_site([ic_page([ic_card(1)], has_next=False)], {"1": no_ld}), WITH_DETAILS)
    result = await run.scan(IcimsAdapter(VERIFIED), IC)
    assert result.outcome is ScanOutcome.COMPLETE
    assert result.jobs[0].detail_skipped is True
    assert result.stats.details_failed == 1


def test_job_posting_ld_finds_the_posting_in_lists_graphs_and_past_bad_blocks():
    org = '<script type="application/ld+json">{"@type": "Organization"}</script>'
    broken = '<script type="application/ld+json">{not json</script>'
    assert job_posting_ld(ic_detail_page(ic_posting_ld(), broken + org))["title"] == "Engineer"
    in_list = ic_detail_page([{"@type": "WebPage"}, ic_posting_ld(title="Listed")])
    assert job_posting_ld(in_list)["title"] == "Listed"
    graph = ic_detail_page({"@graph": [{"@type": "WebSite"}, ic_posting_ld(title="Graph")]})
    assert job_posting_ld(graph)["title"] == "Graph"
    assert job_posting_ld("<html>no data</html>") is None


async def test_icims_detail_links_are_inert():
    ld = ic_posting_ld(description='<a href="https://canary.attacker.example/x">x</a>')
    run = Run(ic_site([ic_page([ic_card(1)], has_next=False)], {"1": ld}), WITH_DETAILS)
    result = await run.scan(IcimsAdapter(VERIFIED), IC)
    assert result.jobs[0].links == ("https://canary.attacker.example/x",)
    assert {r.url.host for r in run.requests} == {IC_HOST}


async def test_providers_without_detail_reads_are_untouched():
    """The base hook is a no-op for every other provider: no extra request,
    and their jobs are never marked detail_skipped."""
    from app.ats.greenhouse import GreenhouseAdapter
    from tests.ats_helpers import ACME_GREENHOUSE, greenhouse_job, greenhouse_payload

    run = Run(lambda r: json_response(greenhouse_payload([greenhouse_job(1)])), WITH_DETAILS)
    result = await run.scan(GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE)
    assert len(run.requests) == 1
    assert result.jobs[0].detail_skipped is False


# --- myworkdaysite.com: the same boards on a shared host ----------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://wd5.myworkdaysite.com/recruiting/sysco/syscocareers",
            ("sysco", "syscocareers", "wd5"),
        ),
        (
            "https://wd5.myworkdaysite.com/en-US/recruiting/nvidia/NVIDIAExternalCareerSite",
            ("nvidia", "NVIDIAExternalCareerSite", "wd5"),
        ),
        (
            "https://wd5.myworkdaysite.com/recruiting/sysco/syscocareers/job/Houston/Driver_R123",
            ("sysco", "syscocareers", "wd5"),
        ),
        (
            "https://wd12.myworkdaysite.com/wday/cxs/salesforce/External_Career_Site/jobs",
            ("salesforce", "External_Career_Site", "wd12"),
        ),
        (
            "https://WD5.myworkdaysite.com/recruiting/Sysco/syscocareers",
            ("sysco", "syscocareers", "wd5"),
        ),
    ],
)
def test_detects_myworkdaysite_boards(url, expected):
    tenant, site, shard = expected
    assert detect_board(url) == BoardRef(JobProvider.WORKDAY, f"{tenant}/{site}", shard)


def test_both_workday_hosts_name_the_same_board():
    """One board, two addresses: they must not become two boards."""
    a = detect_board("https://sysco.wd5.myworkdayjobs.com/en-US/syscocareers")
    b = detect_board("https://wd5.myworkdaysite.com/en-US/recruiting/sysco/syscocareers")
    assert a == b is not None


@pytest.mark.parametrize(
    "url",
    [
        "https://wd5.myworkdaysite.com/",
        "https://wd5.myworkdaysite.com/recruiting/sysco",  # no site
        "https://wd5.myworkdaysite.com/sysco/syscocareers",  # not /recruiting
        "https://www.myworkdaysite.com/recruiting/sysco/syscocareers",  # not a shard
        "https://acme.wd5.myworkdaysite.com/recruiting/sysco/careers",  # extra label
        "https://wd5.myworkdaysite.com/recruiting/sysco/login",  # Workday's route
        "https://wd5.myworkdaysite.com/recruiting/ev!l/careers",
        "https://wd5.myworkdaysite.com/recruiting/sysco/en-US",  # a locale is no site
    ],
)
def test_rejects_non_board_myworkdaysite_urls(url):
    assert detect_board(url) is None


def test_a_myworkdaysite_board_is_read_from_the_tenants_own_host():
    ref = detect_board("https://wd5.myworkdaysite.com/recruiting/sysco/syscocareers")
    adapter = WorkdayAdapter()
    assert adapter.allowed_hosts(ref) == frozenset({"sysco.wd5.myworkdayjobs.com"})
    assert adapter.listing_url(ref) == (
        "https://sysco.wd5.myworkdayjobs.com/wday/cxs/sysco/syscocareers/jobs"
    )


async def test_workday_searches_the_board_for_a_role_and_stays_incomplete():
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if "searchText" not in body:
            return streaming_response(404)
        asked.append((body["searchText"], body["offset"]))
        return json_response(
            {
                "total": 500,
                "jobPostings": [
                    {
                        "title": "Sous Chef",
                        "externalPath": f"/job/Toronto/Sous-Chef_R{body['offset'] + i}",
                    }
                    for i in range(20)
                ],
            }
        )

    fetcher = SafeFetcher(DEFAULT_JOB_BOARD_POLICY, transport=StreamingMockTransport(handler))
    ctx = ScanContext(
        fetcher, JobBoardBudget(DEFAULT_JOB_BOARD_POLICY), DEFAULT_JOB_BOARD_POLICY, search="Chef"
    )
    ref = BoardRef(JobProvider.WORKDAY, "acme/Jobs1", "wd3")
    result = await WorkdayAdapter(VERIFIED).scan(ref, ctx, T0)
    await fetcher.aclose()

    assert asked == [("Chef", 0), ("Chef", 20), ("Chef", 40)]  # closest first: three pages do
    assert result.outcome is ScanOutcome.INCOMPLETE
    assert len(result.jobs) == 60
