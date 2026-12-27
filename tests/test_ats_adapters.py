"""Provider adapters end to end over a mock transport: request shape,
normalization, pagination, malformed input, completeness, and the fixed-host
guarantee. No live ATS."""

from __future__ import annotations

import asyncio
import gzip
import html
import json

import httpx
import pytest

from app.ats.ashby import AshbyAdapter
from app.ats.base import ScanContext
from app.ats.capabilities import ProviderCapabilities
from app.ats.greenhouse import GreenhouseAdapter
from app.ats.lever import LeverAdapter
from app.ats.recruitee import RecruiteeAdapter
from app.ats.smartrecruiters import SmartRecruitersAdapter
from app.ats.workable import WorkableAdapter
from app.domain.budget import JobBoardBudget
from app.domain.job_board import (
    DEFAULT_JOB_BOARD_POLICY,
    EU_REGION,
    BoardRef,
    EmploymentType,
    JobBoardPolicy,
    JobProvider,
    ScanOutcome,
    ScanReason,
    WorkplaceType,
)
from app.net.fetcher import SafeFetcher
from tests.ats_helpers import (
    ACME_ASHBY,
    ACME_GREENHOUSE,
    ACME_LEVER,
    ACME_RECRUITEE,
    ACME_SMARTRECRUITERS,
    ACME_WORKABLE,
    T0,
    VERIFIED,
    ashby_job,
    greenhouse_job,
    greenhouse_payload,
    json_response,
    lever_posting,
    recruitee_offer,
    recruitee_payload,
    smartrecruiters_payload,
    smartrecruiters_posting,
    transport_for,
    workable_account,
    workable_job,
)
from tests.mock_transport import streaming_response


class Run:
    """Runs one adapter scan against a handler, recording requests."""

    def __init__(self, handler, policy: JobBoardPolicy = DEFAULT_JOB_BOARD_POLICY) -> None:
        self.requests: list[httpx.Request] = []

        def recording(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        self.policy = policy
        self.fetcher = SafeFetcher(policy, transport=transport_for(recording))

    async def scan(self, adapter, ref: BoardRef, *, search: str | None = None):
        ctx = ScanContext(self.fetcher, JobBoardBudget(self.policy), self.policy, search=search)
        try:
            return await adapter.scan(ref, ctx, T0)
        finally:
            await self.fetcher.aclose()


# --- Greenhouse -----------------------------------------------------------


async def test_greenhouse_normalizes_a_complete_listing():
    payload = greenhouse_payload([greenhouse_job(1, "Backend Engineer"), greenhouse_job(2)])
    run = Run(lambda r: json_response(payload))
    result = await run.scan(GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE)

    assert result.outcome is ScanOutcome.COMPLETE
    assert result.seen_external_ids == {"1", "2"}
    first = next(j for j in result.jobs if j.external_id == "1")
    assert first.title == "Backend Engineer"
    assert first.locations == ("Remote - US",)
    assert first.department == "Engineering"
    assert first.description_text == "Build things."
    assert first.posted_at is not None and first.provider_updated_at is not None
    request = run.requests[0]
    assert request.url.host == "boards-api.greenhouse.io"
    assert request.url.path == "/v1/boards/acme/jobs"
    assert request.url.params["content"] == "true"


async def test_greenhouse_defaults_are_incomplete_so_nothing_can_close():
    run = Run(lambda r: json_response(greenhouse_payload([greenhouse_job(1)])))
    result = await run.scan(GreenhouseAdapter(), ACME_GREENHOUSE)
    assert result.outcome is ScanOutcome.INCOMPLETE
    assert result.reason is ScanReason.UNVERIFIED_PROVIDER_BEHAVIOR
    assert [j.external_id for j in result.jobs] == ["1"]  # still ingested


async def test_a_greenhouse_board_too_large_with_its_texts_is_listed_without_them():
    listed = [
        {k: v for k, v in greenhouse_job(i, title).items() if k != "content"}
        for i, title in ((1, "Nurse"), (2, "Driver"))
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("content"):
            return json_response(greenhouse_payload([greenhouse_job(1, "x" * 5000)]))
        if request.url.path.endswith("/jobs/1"):
            return json_response(
                greenhouse_job(1, "Nurse", content="&lt;p&gt;On the ward&lt;/p&gt;")
            )
        if request.url.path.endswith("/jobs"):
            return json_response(greenhouse_payload(listed))
        return streaming_response(404)

    policy = JobBoardPolicy(max_response_bytes=3000, max_decompressed_bytes=3000)
    result = await Run(handler, policy).scan(GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE)

    by_id = {j.external_id: j for j in result.jobs}
    assert by_id["1"].description_text == "On the ward"
    # Its text was not read: whatever an earlier scan stored is kept.
    assert by_id["2"].detail_skipped is True
    assert by_id["1"].detail_skipped is False


async def test_greenhouse_total_mismatch_is_incomplete():
    payload = greenhouse_payload([greenhouse_job(1)], total=250)
    result = await Run(lambda r: json_response(payload)).scan(
        GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE
    )
    assert (result.outcome, result.reason) == (ScanOutcome.INCOMPLETE, ScanReason.TOTAL_MISMATCH)


async def test_greenhouse_token_is_escaped_in_the_path():
    run = Run(lambda r: json_response(greenhouse_payload([])))
    ref = BoardRef(JobProvider.GREENHOUSE, "Weird.Token_1")
    await run.scan(GreenhouseAdapter(VERIFIED), ref)
    assert run.requests[0].url.path == "/v1/boards/Weird.Token_1/jobs"
    assert run.requests[0].url.host == "boards-api.greenhouse.io"


# --- Lever ----------------------------------------------------------------


def lever_pages(*pages):
    """Serves pages in order by `skip`, then empty."""

    def handler(request: httpx.Request) -> httpx.Response:
        skip = int(request.url.params["skip"])
        position = 0
        for page in pages:
            if position == skip:
                return json_response(page)
            position += len(page)
        return json_response([])

    return handler


async def test_lever_follows_pagination_until_an_empty_page():
    run = Run(lever_pages([lever_posting("a"), lever_posting("b")], [lever_posting("c")]))
    result = await run.scan(LeverAdapter(VERIFIED), ACME_LEVER)

    assert result.outcome is ScanOutcome.COMPLETE
    assert result.seen_external_ids == {"a", "b", "c"}
    assert [int(r.url.params["skip"]) for r in run.requests] == [0, 2, 3]
    assert run.requests[0].url.params["mode"] == "json"
    assert run.requests[0].url.params["limit"] == "100"
    job = next(j for j in result.jobs if j.external_id == "a")
    assert job.workplace_type is WorkplaceType.REMOTE
    assert job.employment_type is EmploymentType.FULL_TIME
    assert job.locations == ("London", "Remote")


async def test_lever_short_page_is_not_treated_as_the_end():
    """The server may cap pages below `limit`; only an empty page proves the
    end, so a 1-item first page must lead to a second request."""
    run = Run(lever_pages([lever_posting("a")], [lever_posting("b")]))
    result = await run.scan(LeverAdapter(VERIFIED), ACME_LEVER)
    assert result.seen_external_ids == {"a", "b"}
    assert len(run.requests) == 3


async def test_lever_page_limit_makes_the_scan_incomplete():
    policy = JobBoardPolicy(max_pages_per_board=2)
    pages = [[lever_posting(f"a{i}")] for i in range(10)]
    result = await Run(lever_pages(*pages), policy).scan(LeverAdapter(VERIFIED), ACME_LEVER)
    assert (result.outcome, result.reason) == (
        ScanOutcome.INCOMPLETE,
        ScanReason.PAGE_LIMIT_REACHED,
    )
    assert result.seen_external_ids == {"a0", "a1"}


async def test_lever_failure_after_the_first_page_is_incomplete_not_failed():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["skip"] == "0":
            return json_response([lever_posting("a")])
        return streaming_response(503)

    result = await Run(handler).scan(LeverAdapter(VERIFIED), ACME_LEVER)
    assert result.outcome is ScanOutcome.INCOMPLETE
    assert result.reason is ScanReason.PROVIDER_UNAVAILABLE
    assert result.seen_external_ids == {"a"}


async def test_lever_duplicate_ids_across_pages_are_incomplete():
    result = await Run(lever_pages([lever_posting("a")], [lever_posting("a")])).scan(
        LeverAdapter(VERIFIED), ACME_LEVER
    )
    assert (result.outcome, result.reason) == (
        ScanOutcome.INCOMPLETE,
        ScanReason.DUPLICATE_IDENTIFIER,
    )


async def test_lever_eu_region_uses_the_eu_host():
    run = Run(lever_pages([lever_posting("a")]))
    await run.scan(LeverAdapter(VERIFIED), BoardRef(JobProvider.LEVER, "acme", EU_REGION))
    assert {r.url.host for r in run.requests} == {"api.eu.lever.co"}


# --- Ashby ----------------------------------------------------------------


async def test_ashby_skips_unlisted_jobs_and_normalizes():
    payload = {
        "apiVersion": "1",
        "jobs": [
            ashby_job("11111111-1111-1111-1111-111111111111"),
            ashby_job("22222222-2222-2222-2222-222222222222", isListed=False),
        ],
    }
    run = Run(lambda r: json_response(payload))
    result = await run.scan(AshbyAdapter(VERIFIED), ACME_ASHBY)

    assert result.outcome is ScanOutcome.COMPLETE
    assert result.seen_external_ids == {"11111111-1111-1111-1111-111111111111"}
    listed = result.jobs[0]
    assert listed.employment_type is EmploymentType.FULL_TIME
    assert listed.locations == ("Berlin", "Remote")
    assert run.requests[0].url.host == "api.ashbyhq.com"
    assert run.requests[0].url.path == "/posting-api/job-board/acme"


async def test_ashby_missing_id_is_incomplete_unless_the_fallback_is_verified():
    entry = ashby_job()
    del entry["id"]
    handler = lambda r: json_response({"jobs": [entry]})  # noqa: E731

    strict = ProviderCapabilities(single_response_complete=True, empty_listing_authoritative=True)
    result = await Run(handler).scan(AshbyAdapter(strict), ACME_ASHBY)
    assert (result.outcome, result.reason) == (
        ScanOutcome.INCOMPLETE,
        ScanReason.MISSING_IDENTIFIER,
    )

    result = await Run(handler).scan(AshbyAdapter(VERIFIED), ACME_ASHBY)
    assert result.outcome is ScanOutcome.COMPLETE
    assert result.seen_external_ids == {"11111111-1111-1111-1111-111111111111"}


# --- shared failure handling ----------------------------------------------


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (lambda: streaming_response(404), ScanReason.BOARD_NOT_FOUND),
        (lambda: streaming_response(429), ScanReason.RATE_LIMITED),
        (lambda: streaming_response(503), ScanReason.PROVIDER_UNAVAILABLE),
        (lambda: streaming_response(403), ScanReason.UNEXPECTED_STATUS),
        (
            lambda: streaming_response(
                200, content=b"{not json", headers={"content-type": "application/json"}
            ),
            ScanReason.MALFORMED_RESPONSE,
        ),
        (
            lambda: streaming_response(
                200, content=b"<html/>", headers={"content-type": "text/html"}
            ),
            ScanReason.MALFORMED_RESPONSE,
        ),
        (lambda: json_response({"unexpected": "shape"}), ScanReason.MALFORMED_RESPONSE),
        (lambda: json_response([1, 2, 3]), ScanReason.MALFORMED_RESPONSE),
    ],
)
async def test_greenhouse_failures_are_failed_scans_with_a_generic_reason(response, reason):
    result = await Run(lambda r: response()).scan(GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE)
    assert (result.outcome, result.reason) == (ScanOutcome.FAILED, reason)
    assert result.jobs == [] and result.seen_external_ids == frozenset()


async def test_deeply_nested_json_is_malformed_not_a_crash():
    body = b"[" * 100_000 + b"]" * 100_000
    handler = lambda r: streaming_response(  # noqa: E731
        200, content=body, headers={"content-type": "application/json"}
    )
    result = await Run(handler).scan(GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE)
    assert (result.outcome, result.reason) == (ScanOutcome.FAILED, ScanReason.MALFORMED_RESPONSE)


async def test_oversized_response_fails_the_scan_instead_of_truncating():
    policy = JobBoardPolicy(max_response_bytes=1_000)
    big = greenhouse_payload([greenhouse_job(i) for i in range(50)])
    result = await Run(lambda r: json_response(big), policy).scan(
        GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE
    )
    assert (result.outcome, result.reason) == (ScanOutcome.FAILED, ScanReason.RESPONSE_TOO_LARGE)


async def test_redirect_away_from_the_api_host_fails_without_following():
    run = Run(lambda r: streaming_response(302, headers={"location": "https://evil.example.com/x"}))
    result = await run.scan(GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE)
    assert (result.outcome, result.reason) == (ScanOutcome.FAILED, ScanReason.REDIRECT_REJECTED)
    assert {r.url.host for r in run.requests} == {"boards-api.greenhouse.io"}


async def test_entry_with_id_but_bad_fields_is_seen_but_not_ingested():
    """Identified-but-unparseable entries must count as present so they can
    never be read as absent (and so closed)."""
    bad = greenhouse_job(2, title="")
    payload = greenhouse_payload([greenhouse_job(1), bad])
    result = await Run(lambda r: json_response(payload)).scan(
        GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE
    )
    assert result.outcome is ScanOutcome.COMPLETE
    assert [j.external_id for j in result.jobs] == ["1"]
    assert result.seen_external_ids == {"1", "2"}
    assert result.stats.dropped_malformed == 1


async def test_entry_without_id_makes_the_scan_incomplete():
    payload = greenhouse_payload([greenhouse_job(1), {"title": "no id"}])
    result = await Run(lambda r: json_response(payload)).scan(
        GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE
    )
    assert (result.outcome, result.reason) == (
        ScanOutcome.INCOMPLETE,
        ScanReason.MISSING_IDENTIFIER,
    )


async def test_jobs_cap_makes_the_scan_incomplete():
    policy = JobBoardPolicy(max_jobs_per_board=3)
    payload = greenhouse_payload([greenhouse_job(i) for i in range(1, 8)])
    result = await Run(lambda r: json_response(payload), policy).scan(
        GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE
    )
    assert (result.outcome, result.reason) == (ScanOutcome.INCOMPLETE, ScanReason.JOBS_CAP_REACHED)
    assert len(result.jobs) == 3


async def test_hostile_values_are_neutralised_and_stored_urls_are_never_fetched():
    """A posting pointing at a canary host: it is stored as inert data and
    the transport must never see a request to it."""
    hostile = greenhouse_job(
        1,
        title="Hi\x00\x07 there",
        absolute_url="https://canary.attacker.example/steal",
        content="<script>alert(1)</script><p>ok</p>",
    )
    run = Run(
        lambda r: json_response(
            greenhouse_payload([hostile, greenhouse_job(2, absolute_url="javascript:alert(1)")])
        )
    )
    result = await run.scan(GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE)

    assert {r.url.host for r in run.requests} == {"boards-api.greenhouse.io"}
    stored = {j.external_id: j for j in result.jobs}
    assert stored["1"].title == "Hi there"
    assert stored["1"].source_url == "https://canary.attacker.example/steal"
    assert stored["1"].description_text == "ok"
    assert "2" not in stored  # javascript: URL rejected; entry counted as malformed
    assert result.seen_external_ids == {"1", "2"}


async def test_request_budget_exhaustion_fails_the_scan():
    policy = JobBoardPolicy(max_total_requests=0)
    result = await Run(lambda r: json_response(greenhouse_payload([])), policy).scan(
        GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE
    )
    assert (result.outcome, result.reason) == (ScanOutcome.FAILED, ScanReason.BUDGET_EXHAUSTED)


# --- resource bounds ----------------------------------------------------------


HTML = "<p>" + "word " * 100 + "</p>"  # 511 characters
LEVER_PAGE_SIZE = 2


def _greenhouse_board(count, body=HTML):
    payload = greenhouse_payload([greenhouse_job(i, content=body) for i in range(1, count + 1)])
    return GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE, lambda r: json_response(payload)


def _ashby_board(count, body=HTML):
    ids = [f"{i:08d}-1111-1111-1111-111111111111" for i in range(1, count + 1)]
    payload = {"jobs": [ashby_job(i, descriptionHtml=body) for i in ids]}
    return AshbyAdapter(VERIFIED), ACME_ASHBY, lambda r: json_response(payload)


def _lever_board(count, body=HTML):
    postings = [
        lever_posting(f"p{i}", description=body, descriptionPlain=None) for i in range(1, count + 1)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        skip = int(request.url.params["skip"])
        return json_response(postings[skip : skip + LEVER_PAGE_SIZE])

    return LeverAdapter(VERIFIED), ACME_LEVER, handler


BOARDS = pytest.mark.parametrize(
    "make_board",
    [
        pytest.param(_greenhouse_board, id="greenhouse"),
        pytest.param(_lever_board, id="lever-multi-page"),
        pytest.param(_ashby_board, id="ashby"),
    ],
)


def _budget_for(descriptions: int) -> JobBoardPolicy:
    return JobBoardPolicy(
        max_html_chars_per_scan=len(HTML) * descriptions + 5, page_size=LEVER_PAGE_SIZE
    )


@BOARDS
async def test_html_budget_is_one_allowance_per_scan_not_per_page_or_entry(make_board):
    """Seven HTML descriptions against room for three. The first three in
    provider order get text, the rest are skipped (and flagged), every job
    is still ingested, and the scan is still COMPLETE."""
    adapter, ref, handler = make_board(7)
    run = Run(handler, _budget_for(3))
    result = await run.scan(adapter, ref)

    assert result.outcome is ScanOutcome.COMPLETE  # a skipped description is not a skipped job
    assert len(result.jobs) == 7
    assert [bool(j.description_text) for j in result.jobs] == [True] * 3 + [False] * 4
    assert [j.description_skipped for j in result.jobs] == [False] * 3 + [True] * 4
    assert result.stats.descriptions_skipped == 4


async def test_lever_spreads_one_budget_across_pages():
    adapter, ref, handler = _lever_board(7)  # four data pages of two (the last has one)
    run = Run(handler, _budget_for(3))
    result = await run.scan(adapter, ref)

    assert result.stats.pages_fetched == 5  # 4 data pages + the empty page that ends the list
    # The third description is the first entry of page two, so the allowance
    # demonstrably carried over the page boundary rather than resetting.
    assert [j.external_id for j in result.jobs if j.description_text] == ["p1", "p2", "p3"]


@BOARDS
async def test_concurrent_scans_have_independent_budgets(make_board):
    adapter, ref, handler = make_board(5)
    policy = _budget_for(2)
    first, second = await asyncio.gather(
        Run(handler, policy).scan(adapter, ref),  # one shared adapter instance
        Run(handler, policy).scan(adapter, ref),
    )
    for result in (first, second):
        assert [bool(j.description_text) for j in result.jobs] == [True] * 2 + [False] * 3
        assert result.stats.descriptions_skipped == 3


@BOARDS
async def test_a_later_scan_starts_with_a_fresh_budget(make_board):
    adapter, ref, handler = make_board(4)
    policy = _budget_for(2)
    results = [await Run(handler, policy).scan(adapter, ref) for _ in range(2)]
    assert [r.stats.descriptions_skipped for r in results] == [2, 2]
    assert all(sum(bool(j.description_text) for j in r.jobs) == 2 for r in results)


@BOARDS
async def test_plain_text_descriptions_do_not_consume_the_html_budget(make_board):
    adapter, ref, handler = make_board(3, body="plain words " * 50)  # no markup: never parsed
    result = await Run(handler, JobBoardPolicy(max_html_chars_per_scan=0, page_size=2)).scan(
        adapter, ref
    )
    assert all(j.description_text for j in result.jobs)
    assert not any(j.description_skipped for j in result.jobs)
    assert result.stats.descriptions_skipped == 0


async def test_the_default_budget_covers_a_realistic_large_board():
    html = "<p>" + "responsibilities and requirements " * 150 + "</p>"  # ~5 KB each
    payload = greenhouse_payload([greenhouse_job(i, content=html) for i in range(1, 501)])
    result = await Run(lambda r: json_response(payload)).scan(
        GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE
    )
    assert result.stats.descriptions_skipped == 0
    assert all(j.description_text for j in result.jobs)


async def test_a_hostile_nested_description_does_not_stall_the_scan():
    import time

    nested = "<div>" * 30_000 + "x" + "</div>" * 30_000
    payload = greenhouse_payload([greenhouse_job(i, content=nested) for i in range(1, 11)])
    started = time.perf_counter()
    result = await Run(lambda r: json_response(payload)).scan(
        GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE
    )
    assert time.perf_counter() - started < 5.0  # the old parser took ~13s per entry
    assert len(result.jobs) == 10


def test_default_policy_bounds_worst_case_json_memory():
    """json.loads inflates a body ~9x in the worst case (measured: 27 MiB of
    tiny objects -> 238 MiB). Every in-flight board can hold one such
    object graph, so the product of these three numbers is the ceiling."""
    policy = DEFAULT_JOB_BOARD_POLICY
    measured_worst_inflation = 9
    ceiling = (
        policy.max_concurrent_boards * policy.max_decompressed_bytes * measured_worst_inflation
    )
    assert ceiling <= 256 * 1024 * 1024
    assert policy.max_response_bytes <= policy.max_decompressed_bytes


async def test_a_gzip_bomb_over_the_decompressed_cap_fails_before_it_is_parsed():
    """Tiny on the wire (under the compressed cap), huge once inflated."""
    policy = DEFAULT_JOB_BOARD_POLICY
    body = json.dumps({"jobs": [], "pad": "a" * (policy.max_decompressed_bytes + 1024)}).encode()
    compressed = gzip.compress(body)
    assert len(compressed) < policy.max_response_bytes

    handler = lambda r: streaming_response(  # noqa: E731
        200,
        content=compressed,
        headers={"content-type": "application/json", "content-encoding": "gzip"},
    )
    result = await Run(handler).scan(GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE)
    assert (result.outcome, result.reason) == (ScanOutcome.FAILED, ScanReason.RESPONSE_TOO_LARGE)


async def test_a_body_over_the_compressed_cap_fails_closed():
    policy = DEFAULT_JOB_BOARD_POLICY
    body = b'{"jobs": [], "pad": "' + b"a" * (policy.max_response_bytes + 10) + b'"}'
    result = await Run(
        lambda r: streaming_response(
            200, content=body, headers={"content-type": "application/json"}
        )
    ).scan(GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE)
    assert (result.outcome, result.reason) == (ScanOutcome.FAILED, ScanReason.RESPONSE_TOO_LARGE)


async def test_a_listing_just_under_the_caps_is_still_ingested():
    padding = "x" * 20_000
    payload = greenhouse_payload(
        [greenhouse_job(i, title=f"T{i} {padding}") for i in range(1, 300)]
    )
    assert len(json.dumps(payload)) < DEFAULT_JOB_BOARD_POLICY.max_response_bytes
    result = await Run(lambda r: json_response(payload)).scan(
        GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE
    )
    assert result.outcome is ScanOutcome.COMPLETE and len(result.jobs) == 299


@pytest.mark.parametrize("location", ["https://[bad/x", "https://ex\x00ample.com/"])
async def test_a_malformed_redirect_is_a_redirect_rejection_not_an_unexpected_error(location):
    run = Run(lambda r: streaming_response(302, headers={"location": location}))
    result = await run.scan(GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE)
    assert (result.outcome, result.reason) == (ScanOutcome.FAILED, ScanReason.REDIRECT_REJECTED)


# --- Greenhouse content is entity-escaped markup --------------------------------------

ESCAPED_CONTENT = "&lt;p&gt;We build &amp;amp; ship &lt;b&gt;software&lt;/b&gt;.&lt;/p&gt;"


async def test_greenhouse_escaped_content_is_stored_as_clean_text():
    payload = greenhouse_payload([greenhouse_job(1, content=ESCAPED_CONTENT)])
    result = await Run(lambda r: json_response(payload)).scan(
        GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE
    )
    (job,) = result.jobs
    assert job.description_text == "We build & ship software."
    assert "&lt;" not in job.description_text and "<" not in job.description_text


async def test_greenhouse_content_with_real_tags_is_still_parsed_as_before():
    payload = greenhouse_payload([greenhouse_job(1, content="<p>We build <b>software</b>.</p>")])
    result = await Run(lambda r: json_response(payload)).scan(
        GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE
    )
    assert result.jobs[0].description_text == "We build software."


async def test_unescaped_greenhouse_html_is_charged_to_the_html_budget():
    """Escaped content used to bypass the budget (no '<' to trigger parsing).
    Once it is real HTML it must be accounted for like any other."""
    payload = greenhouse_payload([greenhouse_job(i, content=ESCAPED_CONTENT) for i in range(1, 6)])
    charged = len(html.unescape(ESCAPED_CONTENT))  # what the parser is actually handed
    budget_for_two = charged * 2 + 5
    result = await Run(
        lambda r: json_response(payload), JobBoardPolicy(max_html_chars_per_scan=budget_for_two)
    ).scan(GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE)

    assert [bool(j.description_text) for j in result.jobs] == [True] * 2 + [False] * 3
    assert [j.description_skipped for j in result.jobs] == [False] * 2 + [True] * 3
    assert result.stats.descriptions_skipped == 3


async def test_greenhouse_escaped_description_does_not_leak_markup_through_the_database(db_session):
    """The whole path: escaped payload -> adapter -> database row."""
    from sqlalchemy import select

    from app.db import job_ingest as job_ingest_db
    from app.models.job_posting import JobPosting
    from tests.ats_helpers import discovered

    payload = greenhouse_payload([greenhouse_job(1, content=ESCAPED_CONTENT)])
    scan = await Run(lambda r: json_response(payload)).scan(
        GreenhouseAdapter(VERIFIED), ACME_GREENHOUSE
    )
    await job_ingest_db.apply_board_scan(
        db_session,
        research_run_id=None,
        domain="acme.com",
        board=discovered(ACME_GREENHOUSE),
        scan=scan,
    )
    row = await db_session.scalar(select(JobPosting))
    assert row.description_text == "We build & ship software."


# --- SmartRecruiters ------------------------------------------------------


def smartrecruiters_pages(postings, total=None, details=None):
    """Serves postings by offset/limit, reporting a fixed totalFound, and the
    details given by posting id."""
    total = len(postings) if total is None else total

    def handler(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/postings"):
            detail = (details or {}).get(request.url.path.rsplit("/", 1)[1])
            return json_response(detail) if detail else streaming_response(404)
        offset = int(request.url.params["offset"])
        limit = int(request.url.params["limit"])
        page = postings[offset : offset + limit]
        return json_response(smartrecruiters_payload(page, total=total, offset=offset, limit=limit))

    return handler


async def test_smartrecruiters_normalizes_a_complete_listing():
    postings = [smartrecruiters_posting("100", "Backend Engineer"), smartrecruiters_posting("200")]
    run = Run(smartrecruiters_pages(postings))
    result = await run.scan(SmartRecruitersAdapter(VERIFIED), ACME_SMARTRECRUITERS)

    assert result.outcome is ScanOutcome.COMPLETE
    assert result.seen_external_ids == {"100", "200"}
    first = next(j for j in result.jobs if j.external_id == "100")
    assert first.title == "Backend Engineer"
    assert first.department == "Engineering"
    assert first.employment_type is EmploymentType.FULL_TIME
    assert first.locations == ("Berlin, Germany",)
    assert first.source_url == "https://jobs.smartrecruiters.com/acme/100"
    assert first.description_text is None and first.detail_skipped  # its detail was a 404
    request = run.requests[0]
    assert request.url.host == "api.smartrecruiters.com"
    assert request.url.path == "/v1/companies/acme/postings"
    assert request.url.params["limit"] == "100"


async def test_smartrecruiters_pages_until_totalfound_is_reached():
    policy = JobBoardPolicy(page_size=2)
    postings = [smartrecruiters_posting(str(i)) for i in range(1, 6)]
    run = Run(smartrecruiters_pages(postings), policy)
    result = await run.scan(SmartRecruitersAdapter(VERIFIED), ACME_SMARTRECRUITERS)

    assert result.outcome is ScanOutcome.COMPLETE
    assert len(result.jobs) == 5
    listings = [r for r in run.requests if r.url.path.endswith("/postings")]
    assert [int(r.url.params["offset"]) for r in listings] == [0, 2, 4]


async def test_smartrecruiters_remote_and_hybrid_flags_set_the_workplace():
    remote = smartrecruiters_posting("1", location={"remote": True, "fullLocation": "Anywhere"})
    hybrid = smartrecruiters_posting("2", location={"hybrid": True, "fullLocation": "Berlin"})
    result = await Run(smartrecruiters_pages([remote, hybrid])).scan(
        SmartRecruitersAdapter(VERIFIED), ACME_SMARTRECRUITERS
    )
    by_id = {j.external_id: j for j in result.jobs}
    assert by_id["1"].workplace_type is WorkplaceType.REMOTE
    assert by_id["2"].workplace_type is WorkplaceType.HYBRID


async def test_smartrecruiters_defaults_are_incomplete_but_still_ingest():
    run = Run(smartrecruiters_pages([smartrecruiters_posting("100")]))
    result = await run.scan(SmartRecruitersAdapter(), ACME_SMARTRECRUITERS)
    assert result.outcome is ScanOutcome.INCOMPLETE
    assert result.reason is ScanReason.UNVERIFIED_PROVIDER_BEHAVIOR
    assert [j.external_id for j in result.jobs] == ["100"]


async def test_smartrecruiters_entry_without_a_company_is_dropped():
    good = smartrecruiters_posting("1")
    orphan = smartrecruiters_posting("2", company={})
    result = await Run(smartrecruiters_pages([good, orphan])).scan(
        SmartRecruitersAdapter(VERIFIED), ACME_SMARTRECRUITERS
    )
    assert [j.external_id for j in result.jobs] == ["1"]  # no URL buildable for the orphan
    assert result.seen_external_ids == {"1", "2"}  # counted present, never read as absent


async def test_smartrecruiters_reads_the_text_of_a_posting_from_its_detail():
    detail = {"jobAd": {"sections": {"jobDescription": {"text": "<p>Run the line.</p>"}}}}
    run = Run(smartrecruiters_pages([smartrecruiters_posting("1")], details={"1": detail}))
    result = await run.scan(SmartRecruitersAdapter(VERIFIED), ACME_SMARTRECRUITERS)
    [found] = result.jobs
    assert (found.description_text, found.detail_skipped) == ("Run the line.", False)


async def test_a_searched_board_is_never_a_complete_listing():
    run = Run(smartrecruiters_pages([smartrecruiters_posting("1", "Sous Chef")]))
    result = await run.scan(
        SmartRecruitersAdapter(VERIFIED), ACME_SMARTRECRUITERS, search="Sous Chef"
    )
    assert run.requests[0].url.params["q"] == "Sous Chef"
    assert result.outcome is ScanOutcome.INCOMPLETE  # or the other jobs would be closed
    assert [j.title for j in result.jobs] == ["Sous Chef"]


# --- Workable -------------------------------------------------------------


async def test_workable_normalizes_a_single_response_board():
    account = workable_account(
        [workable_job("AAA111"), workable_job("BBB222", telecommuting=False)]
    )
    run = Run(lambda r: json_response(account))
    result = await run.scan(WorkableAdapter(VERIFIED), ACME_WORKABLE)

    assert result.outcome is ScanOutcome.COMPLETE
    assert result.seen_external_ids == {"AAA111", "BBB222"}
    remote = next(j for j in result.jobs if j.external_id == "AAA111")
    assert remote.workplace_type is WorkplaceType.REMOTE
    assert remote.employment_type is EmploymentType.FULL_TIME
    assert remote.department == "Engineering"
    assert remote.locations == ("Berlin, BE, Germany",)
    assert remote.description_text == "Build things."
    assert remote.source_url == "https://apply.workable.com/acme/j/AAA111/"
    request = run.requests[0]
    assert request.url.host == "apply.workable.com"
    assert request.url.path == "/api/v1/widget/accounts/acme"
    assert request.url.params["details"] == "true"


async def test_workable_falls_back_to_top_level_location():
    job = workable_job("CCC333", locations=None, city="Paris", country="France")
    result = await Run(lambda r: json_response(workable_account([job]))).scan(
        WorkableAdapter(VERIFIED), ACME_WORKABLE
    )
    assert result.jobs[0].locations == ("Paris, France",)


async def test_workable_defaults_are_incomplete_but_still_ingest():
    result = await Run(lambda r: json_response(workable_account([workable_job("AAA111")]))).scan(
        WorkableAdapter(), ACME_WORKABLE
    )
    assert result.outcome is ScanOutcome.INCOMPLETE
    assert result.reason is ScanReason.UNVERIFIED_PROVIDER_BEHAVIOR
    assert [j.external_id for j in result.jobs] == ["AAA111"]


# --- Recruitee ------------------------------------------------------------


async def test_recruitee_normalizes_a_single_response_board():
    payload = recruitee_payload(
        [recruitee_offer(2790209), recruitee_offer(2790210, remote=False, hybrid=True)]
    )
    run = Run(lambda r: json_response(payload))
    result = await run.scan(RecruiteeAdapter(VERIFIED), ACME_RECRUITEE)

    assert result.outcome is ScanOutcome.COMPLETE
    assert result.seen_external_ids == {"2790209", "2790210"}
    first = next(j for j in result.jobs if j.external_id == "2790209")
    assert first.workplace_type is WorkplaceType.REMOTE
    assert first.employment_type is EmploymentType.FULL_TIME
    assert first.department == "Engineering"
    assert first.locations == ("Berlin, Germany",)
    assert first.posted_at is not None
    assert first.description_text == "Build things."
    assert first.source_url == "https://acme.recruitee.com/o/2790209"
    hybrid = next(j for j in result.jobs if j.external_id == "2790210")
    assert hybrid.workplace_type is WorkplaceType.HYBRID
    request = run.requests[0]
    assert request.url.host == "acme.recruitee.com"
    assert request.url.path == "/api/offers/"


async def test_recruitee_keeps_every_place_a_remote_offer_is_open_in():
    islamabad = {"city": "Islamabad", "state": "Islamabad", "country": "Pakistan"}
    delhi = {"city": "Delhi", "state": None, "country": "India"}
    offers = [
        recruitee_offer(
            1, location="Remote job", country_code="PK", locations=[islamabad, delhi, "?"]
        ),
        recruitee_offer(2, location="Remote job", country_code=None, locations=[]),
    ]
    run = Run(lambda r: json_response(recruitee_payload(offers)))
    named, unnamed = (await run.scan(RecruiteeAdapter(VERIFIED), ACME_RECRUITEE)).jobs
    assert named.locations == ("Islamabad, Islamabad, Pakistan", "Delhi, India")
    assert (named.country, named.workplace_type) == ("PK", WorkplaceType.REMOTE)
    assert (unnamed.locations, unnamed.country) == (("Remote job",), None)


async def test_recruitee_uses_the_company_subdomain_as_its_only_host():
    run = Run(lambda r: json_response(recruitee_payload([recruitee_offer()])))
    await run.scan(RecruiteeAdapter(VERIFIED), BoardRef(JobProvider.RECRUITEE, "other-co"))
    assert {r.url.host for r in run.requests} == {"other-co.recruitee.com"}


async def test_recruitee_defaults_are_incomplete_but_still_ingest():
    result = await Run(lambda r: json_response(recruitee_payload([recruitee_offer()]))).scan(
        RecruiteeAdapter(), ACME_RECRUITEE
    )
    assert result.outcome is ScanOutcome.INCOMPLETE
    assert result.reason is ScanReason.UNVERIFIED_PROVIDER_BEHAVIOR
    assert len(result.jobs) == 1


# --- new providers: shared failure handling -------------------------------

_NEW_PROVIDERS = pytest.mark.parametrize(
    ("adapter", "ref"),
    [
        pytest.param(SmartRecruitersAdapter(VERIFIED), ACME_SMARTRECRUITERS, id="smartrecruiters"),
        pytest.param(WorkableAdapter(VERIFIED), ACME_WORKABLE, id="workable"),
        pytest.param(RecruiteeAdapter(VERIFIED), ACME_RECRUITEE, id="recruitee"),
    ],
)


@_NEW_PROVIDERS
async def test_new_provider_404_is_a_failed_scan(adapter, ref):
    result = await Run(lambda r: streaming_response(404)).scan(adapter, ref)
    assert (result.outcome, result.reason) == (ScanOutcome.FAILED, ScanReason.BOARD_NOT_FOUND)
    assert result.jobs == [] and result.seen_external_ids == frozenset()


@_NEW_PROVIDERS
async def test_new_provider_unexpected_shape_is_malformed(adapter, ref):
    result = await Run(lambda r: json_response({"unexpected": "shape"})).scan(adapter, ref)
    assert (result.outcome, result.reason) == (ScanOutcome.FAILED, ScanReason.MALFORMED_RESPONSE)


@_NEW_PROVIDERS
async def test_new_provider_stored_urls_are_never_fetched(adapter, ref):
    """Descriptions pointing at a canary host are inert data: the transport
    must only ever see the provider's own API host."""
    run = Run(lambda r: _hostile_listing(ref))
    await run.scan(adapter, ref)
    assert all("canary.attacker.example" not in r.url.host for r in run.requests)


def _hostile_listing(ref: BoardRef) -> httpx.Response:
    hostile = "<a href='https://canary.attacker.example/steal'>apply</a>"
    if ref.provider is JobProvider.SMARTRECRUITERS:
        return json_response(smartrecruiters_payload([smartrecruiters_posting("1")]))
    if ref.provider is JobProvider.WORKABLE:
        return json_response(workable_account([workable_job("AAA111", description=hostile)]))
    return json_response(recruitee_payload([recruitee_offer(1, description=hostile)]))
