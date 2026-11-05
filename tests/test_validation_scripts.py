"""The manual provider-validation scripts (scripts/validate_ats_provider*.py).

They are never run in CI against a live ATS, but their *logic* is: a validation
script that can report a failed fetch as "a board with zero postings" would
corrupt the evidence capability flags are decided on. These tests pin that
every way a listing can come back is reported as what it is, and that the
extended probe's throttle, request cap, 429/5xx stop and cache behave as
documented. No network."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
import types
from pathlib import Path

import pytest

from app.ats.registry import default_adapters
from app.domain.job_board import BoardRef, JobProvider
from app.domain.website_discovery import DiscoveryFailureReason
from app.net.fetcher import FetchedResponse, FetchError
from tests.ats_helpers import (
    ACME_ASHBY,
    ACME_GREENHOUSE,
    ACME_LEVER,
    ACME_RECRUITEE,
    ACME_SMARTRECRUITERS,
    ACME_WORKABLE,
    ashby_job,
    greenhouse_job,
    greenhouse_payload,
    lever_posting,
    recruitee_offer,
    recruitee_payload,
    smartrecruiters_payload,
    smartrecruiters_posting,
    workable_account,
    workable_job,
)

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name: str, filename: str) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


committed = _load("validate_ats_provider_under_test", "validate_ats_provider.py")
extended = _load("validate_ats_provider_extended_under_test", "validate_ats_provider_extended.py")

REFS = {
    JobProvider.GREENHOUSE: ACME_GREENHOUSE,
    JobProvider.LEVER: ACME_LEVER,
    JobProvider.ASHBY: ACME_ASHBY,
    JobProvider.SMARTRECRUITERS: ACME_SMARTRECRUITERS,
    JobProvider.WORKABLE: ACME_WORKABLE,
    JobProvider.RECRUITEE: ACME_RECRUITEE,
    JobProvider.WORKDAY: BoardRef(JobProvider.WORKDAY, "acme/AcmeCareers", "wd5"),
    JobProvider.ICIMS: BoardRef(JobProvider.ICIMS, "careers-acme"),
}
JOBS = 3
IC_HOST = "careers-acme.icims.com"


def workday_posting(i: int) -> dict:
    return {
        "title": f"Engineer {i}",
        "externalPath": f"/job/US-CA-Santa-Clara/Engineer-{i}_JR{i}",
        "locationsText": "US, CA, Santa Clara",
        "bulletFields": [f"JR{i}"],
    }


def icims_card_html(i: int) -> str:
    return (
        f'<li class="iCIMS_JobCardItem"><span>Job Locations</span><span>US-CA-San Jose</span>'
        f'<a href="https://{IC_HOST}/jobs/{i}/engineer-{i}/job?in_iframe=1" class="iCIMS_Anchor">'
        f"<h3>Engineer {i}</h3></a></li>"
    )


def icims_page_html(count: int) -> str:
    cards = "".join(icims_card_html(i) for i in range(1, count + 1))
    return f'<html><body><ul class="iCIMS_JobsTable">{cards}</ul></body></html>'


def payload_for(provider: JobProvider, count: int = JOBS):
    if provider is JobProvider.GREENHOUSE:
        return greenhouse_payload([greenhouse_job(i) for i in range(1, count + 1)])
    if provider is JobProvider.LEVER:
        return [lever_posting(f"p{i}") for i in range(1, count + 1)]
    if provider is JobProvider.SMARTRECRUITERS:
        return smartrecruiters_payload(
            [smartrecruiters_posting(str(i)) for i in range(1, count + 1)]
        )
    if provider is JobProvider.WORKABLE:
        return workable_account([workable_job(f"CODE{i}") for i in range(1, count + 1)])
    if provider is JobProvider.RECRUITEE:
        return recruitee_payload([recruitee_offer(i) for i in range(1, count + 1)])
    if provider is JobProvider.WORKDAY:
        return {"total": count, "jobPostings": [workday_posting(i) for i in range(1, count + 1)]}
    if provider is JobProvider.ICIMS:
        # The committed script's probe hands iCIMS pages over already parsed.
        cards = [{"id": str(i), "title": f"Engineer {i}"} for i in range(1, count + 1)]
        return {"cards": cards, "has_next": False}
    ids = [f"{i:08d}-1111-1111-1111-111111111111" for i in range(1, count + 1)]
    return {"jobs": [ashby_job(i) for i in ids]}


# A scenario is (status | "fetch_failed", body); body is a JSON-able object,
# raw bytes, or None for an empty body.
SCENARIOS = {
    "fetch_failed": ("fetch_failed", None),
    "http_error": (404, b"Not Found"),
    "malformed": (200, b"<html>not json</html>"),
    "wrong_shape": (200, json.dumps("a string, not a listing").encode()),
    "empty": (200, "EMPTY"),
    "ok": (200, "OK"),
}
EXPECTED_STATE = {
    "fetch_failed": "fetch_failed",
    "http_error": "http_error",
    "malformed": "malformed",
    "wrong_shape": "malformed",
    "empty": "empty",
    "ok": "ok",
}
# Both scripts cover every provider.
assert set(committed.FACTS) == set(extended.PROBES) == set(JobProvider)
PROVIDERS = pytest.mark.parametrize("provider", list(extended.PROBES), ids=lambda p: p.value)
SCENARIO = pytest.mark.parametrize("scenario", list(SCENARIOS))


def body_for(provider: JobProvider, scenario: str, *, html: bool = False) -> tuple[object, bytes]:
    """`html`: serve iCIMS as the wire carries it (the extended script parses
    pages itself); otherwise as the committed script's probe returns it."""
    status, body = SCENARIOS[scenario]
    if html and provider is JobProvider.ICIMS and body in ("OK", "EMPTY"):
        return status, icims_page_html(JOBS if body == "OK" else 0).encode()
    if body == "OK":
        body = json.dumps(payload_for(provider)).encode()
    elif body == "EMPTY":
        empty_bodies = {
            JobProvider.GREENHOUSE: {"jobs": [], "meta": {"total": 0}},
            JobProvider.LEVER: [],
            JobProvider.SMARTRECRUITERS: {"content": [], "totalFound": 0},
            JobProvider.RECRUITEE: {"offers": []},
            JobProvider.WORKDAY: {"total": 0, "jobPostings": []},
            JobProvider.ICIMS: {"cards": [], "has_next": False},
        }
        empty = empty_bodies.get(provider, {"jobs": []})  # Ashby and Workable use "jobs"
        body = json.dumps(empty).encode()
    return status, body if isinstance(body, bytes) else b""


def lever_slice(raw: bytes, url: str) -> bytes:
    """Serve a Lever listing the way the API does: honouring skip and limit."""
    from urllib.parse import parse_qs, urlsplit

    try:
        items = json.loads(raw)
    except ValueError:
        return raw  # a malformed body stays malformed on every page
    if not isinstance(items, list):
        return raw
    query = parse_qs(urlsplit(url).query)
    skip = int(query.get("skip", ["0"])[0])
    limit = int(query["limit"][0]) if "limit" in query else None
    return json.dumps(items[skip : skip + limit] if limit else items[skip:]).encode()


# --- committed script -----------------------------------------------------------------


@PROVIDERS
@SCENARIO
async def test_committed_script_reports_what_actually_came_back(provider, scenario, monkeypatch):
    status, body = body_for(provider, scenario)

    async def fake_probe(adapter, ref, fetcher, **kwargs):
        url = adapter.listing_url(ref, **kwargs)
        if status == "fetch_failed":
            return {"url": url, "fetch_error": "response_too_large"}
        raw = lever_slice(body, url) if provider is JobProvider.LEVER else body
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        return {"url": url, "status": status, "content_type": "application/json", "payload": parsed}

    monkeypatch.setattr(committed, "probe", fake_probe)
    facts = await committed.FACTS[provider](default_adapters()[provider], REFS[provider], None)

    assert facts["listing_state"] == EXPECTED_STATE[scenario]
    if EXPECTED_STATE[scenario] in ("fetch_failed", "http_error", "malformed"):
        # The crux of D1: no numbers at all, so nothing can read as "0 postings".
        assert set(facts) == {"listing_state", "status", "fetch_error"}
    else:
        counts = [facts.get("entries", facts.get("default_page_size_no_limit"))]
        assert counts == [0 if scenario == "empty" else JOBS]


def test_a_failed_fetch_is_not_zero_entries():
    """The original defect, literally: ashby/openai printed `entries: 0`."""
    facts = asyncio.run(_ashby_facts_with(lambda *a, **k: _failed()))
    assert facts["listing_state"] == "fetch_failed"
    assert "entries" not in facts and facts["fetch_error"] == "response_too_large"


async def _failed():
    return {"url": "u", "fetch_error": "response_too_large"}


async def _ashby_facts_with(fake):
    original = committed.probe
    committed.probe = fake
    try:
        return await committed.ashby_facts(default_adapters()[JobProvider.ASHBY], ACME_ASHBY, None)
    finally:
        committed.probe = original


@pytest.mark.parametrize(
    ("scenario", "exit_code"),
    [("fetch_failed", 2), ("http_error", 2), ("malformed", 2), ("empty", None), ("ok", None)],
)
async def test_committed_script_exit_status_reflects_the_board_listing(
    scenario, exit_code, monkeypatch, capsys
):
    provider = JobProvider.ASHBY
    status, body = body_for(provider, scenario)

    async def fake_probe(adapter, ref, fetcher, **kwargs):
        url = adapter.listing_url(ref, **kwargs)
        if status == "fetch_failed":
            return {"url": url, "fetch_error": "response_too_large"}
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = None
        return {"url": url, "status": status, "content_type": "application/json", "payload": parsed}

    monkeypatch.setattr(committed, "probe", fake_probe)
    monkeypatch.setattr(sys, "argv", ["validate_ats_provider.py", "ashby", "acme"])

    if exit_code is None:
        await committed.main()
    else:
        with pytest.raises(SystemExit) as raised:
            await committed.main()
        assert raised.value.code == exit_code
    report = json.loads(capsys.readouterr().out)
    assert report["board"]["listing_state"] == EXPECTED_STATE[scenario]
    # Secondary probes (case-swap, nonexistent board) are labelled too.
    assert "listing_state" in report["nonexistent_board"]


# --- extended script: listing state ---------------------------------------------------


class FakeProber:
    """Serves scripted captures; honours Lever's skip/limit."""

    def __init__(self, provider: JobProvider, scenario: str) -> None:
        self.provider, self.scenario = provider, scenario
        self.captures: list = []
        self.requests = 0

    async def post(self, adapter, ref, url, query):
        return await self.get(adapter, ref, url)

    async def get(self, adapter, ref, url, repeat=0):
        self.requests += 1
        status, body = body_for(self.provider, self.scenario, html=True)
        if status == "fetch_failed":
            capture = extended.Capture(url, None, None, None, b"", error="response_too_large")
        else:
            if self.provider is JobProvider.LEVER and "skip=" in url and status == 200:
                body = lever_slice(body, url)
            capture = extended.Capture(url, status, "application/json", url, body)
        self.captures.append(capture)
        return capture

    async def aclose(self) -> None:
        return None


ARGS = types.SimpleNamespace(stability=False, case_check=False)


@PROVIDERS
@SCENARIO
async def test_extended_script_reports_what_actually_came_back(provider, scenario):
    facts = await extended.PROBES[provider](
        FakeProber(provider, scenario), default_adapters()[provider], REFS[provider], ARGS
    )
    facts.pop("_captures", None)
    assert facts["listing_state"] == EXPECTED_STATE[scenario]

    if EXPECTED_STATE[scenario] in ("fetch_failed", "http_error", "malformed"):
        assert set(facts) == {"listing_state", "status", "fetch_error"}  # no numbers to misread
    elif provider is JobProvider.LEVER:
        walk = facts["walk"]
        assert walk["complete"] is True and walk["terminal_page_is_empty_200"] is True
        assert walk["equals_default_listing_count"] is True
        assert facts["default_listing_entries_no_limit"] == (0 if scenario == "empty" else JOBS)
    else:
        assert facts["entries"] == (0 if scenario == "empty" else JOBS)


async def test_a_failed_lever_walk_page_cannot_pass_as_equal_to_the_default_listing():
    """Before the fix, a walk whose pages all failed 'equalled' the default
    listing (0 == 0)."""

    class FailingWalk(FakeProber):
        async def get(self, adapter, ref, url, repeat=0):
            if "skip=0&limit=100" in url:
                self.requests += 1
                capture = extended.Capture(
                    url, 500 - 1, "application/json", url, b"oops"
                )  # 499: not 200
                self.captures.append(capture)
                return capture
            return await super().get(adapter, ref, url, repeat)

    facts = await extended.PROBES[JobProvider.LEVER](
        FailingWalk(JobProvider.LEVER, "ok"),
        default_adapters()[JobProvider.LEVER],
        ACME_LEVER,
        ARGS,
    )
    walk = facts["walk"]
    assert walk["complete"] is False
    assert walk["equals_default_listing_count"] is None
    assert walk["same_id_set_as_default_listing"] is None
    assert walk["page_states"] == ["http_error"]


@pytest.mark.parametrize(
    ("scenario", "exit_code"),
    [("fetch_failed", 2), ("http_error", 2), ("malformed", 2), ("empty", None), ("ok", None)],
)
async def test_extended_script_exit_status_reflects_the_primary_listing(
    scenario, exit_code, monkeypatch, capsys
):
    monkeypatch.setattr(
        extended, "Prober", lambda **kwargs: FakeProber(JobProvider.GREENHOUSE, scenario)
    )
    monkeypatch.setattr(sys, "argv", ["x", "greenhouse", "acme", "--no-case-check"])
    if exit_code is None:
        await extended.main()
    else:
        with pytest.raises(SystemExit) as raised:
            await extended.main()
        assert raised.value.code == exit_code
    report = json.loads(capsys.readouterr().out)
    assert report["facts"]["listing_state"] == EXPECTED_STATE[scenario]
    # An unusable listing never reaches the adapter replay (no fake "evidence").
    assert ("adapter_replay" in report) == (exit_code is None)


async def test_extended_script_exits_3_when_the_provider_pushes_back(monkeypatch, capsys):
    class Pushback(FakeProber):
        async def get(self, *args, **kwargs):
            raise extended.StopProbe("429 from boards-api.greenhouse.io - stopping")

    monkeypatch.setattr(extended, "Prober", lambda **kw: Pushback(JobProvider.GREENHOUSE, "ok"))
    monkeypatch.setattr(sys, "argv", ["x", "greenhouse", "acme"])
    with pytest.raises(SystemExit) as raised:
        await extended.main()
    assert raised.value.code == 3
    assert "429" in json.loads(capsys.readouterr().out)["stopped"]


# --- extended script: throttle, cap, stop, cache --------------------------------------


class ScriptedFetcher:
    """Stands in for SafeFetcher inside Prober: returns scripted responses."""

    def __init__(self, statuses: list[int | str]) -> None:
        self.statuses = list(statuses)
        self.calls: list[tuple[str, float]] = []

    async def fetch(
        self, url, *, budget, allowed_hosts=None, accept_content_types=None, json_body=None
    ):
        self.calls.append((url, time.monotonic()))
        status = self.statuses.pop(0) if self.statuses else 200
        if status == "fetch_error":
            raise FetchError(DiscoveryFailureReason.RESPONSE_TOO_LARGE, "too big")
        return FetchedResponse(
            url=url, status_code=int(status), content_type="application/json", body=b'{"jobs": []}'
        )

    async def aclose(self) -> None:
        return None


def make_prober(fetcher: ScriptedFetcher, **kwargs):
    prober = extended.Prober(
        interval=kwargs.pop("interval", 0.0),
        max_requests=kwargs.pop("max_requests", 10),
        cache_dir=kwargs.pop("cache_dir", None),
    )
    prober._fetcher = fetcher
    return prober


GH = default_adapters()[JobProvider.GREENHOUSE]


async def get(prober, n: int, repeat: int = 0):
    return await prober.get(
        GH, ACME_GREENHOUSE, f"https://boards-api.greenhouse.io/v1/boards/acme/{n}", repeat
    )


async def test_the_request_cap_stops_the_probe_before_the_next_request():
    fetcher = ScriptedFetcher([200, 200, 200])
    prober = make_prober(fetcher, max_requests=2)
    await get(prober, 1)
    await get(prober, 2)
    with pytest.raises(extended.StopProbe, match="request cap"):
        await get(prober, 3)
    assert len(fetcher.calls) == 2 and prober.requests == 2


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
async def test_429_and_5xx_stop_the_probe_immediately(status):
    fetcher = ScriptedFetcher([200, status, 200])
    prober = make_prober(fetcher)
    await get(prober, 1)
    with pytest.raises(extended.StopProbe, match=str(status)):
        await get(prober, 2)
    assert len(fetcher.calls) == 2  # nothing after the push-back is attempted


@pytest.mark.parametrize("status", [200, 301, 404])
async def test_ordinary_statuses_do_not_stop_the_probe(status):
    prober = make_prober(ScriptedFetcher([status, 200]))
    first = await get(prober, 1)
    await get(prober, 2)
    assert first.status == status and prober.requests == 2


async def test_a_fetch_error_is_captured_not_raised_and_does_not_stop_the_probe():
    prober = make_prober(ScriptedFetcher(["fetch_error", 200]))
    failed = await get(prober, 1)
    assert failed.error == "response_too_large" and failed.status is None
    await get(prober, 2)
    assert prober.requests == 2


async def test_requests_are_spaced_by_the_interval():
    fetcher = ScriptedFetcher([200, 200, 200])
    prober = make_prober(fetcher, interval=0.15)
    for n in range(3):
        await get(prober, n)
    gaps = [b[1] - a[1] for a, b in zip(fetcher.calls, fetcher.calls[1:], strict=False)]
    assert all(gap >= 0.14 for gap in gaps), gaps


async def test_the_cache_serves_repeat_reads_without_a_request_or_a_throttle_wait(tmp_path):
    fetcher = ScriptedFetcher([200, 404, 200])
    prober = make_prober(fetcher, cache_dir=tmp_path, interval=5.0)
    started = time.monotonic()
    first = await get(prober, 1)
    again = await get(prober, 1)  # cached: no request, and no 5 s wait
    assert time.monotonic() - started < 2
    assert again.body == first.body and len(fetcher.calls) == 1 and prober.requests == 1

    other = await get(prober, 1, repeat=1)  # a different repeat is a different capture
    assert len(fetcher.calls) == 2 and other.status == 404


async def test_failed_fetches_are_not_cached(tmp_path):
    fetcher = ScriptedFetcher(["fetch_error", 200])
    prober = make_prober(fetcher, cache_dir=tmp_path)
    assert (await get(prober, 1)).error == "response_too_large"
    assert (await get(prober, 1)).status == 200  # retried, not served from a cached failure
    assert len(fetcher.calls) == 2


def test_a_cache_dir_inside_the_repository_is_refused():
    inside = extended.REPO_ROOT / "docs" / "ats-validation" / "cache"
    with pytest.raises(ValueError, match="outside the repository"):
        extended.Prober(interval=0, max_requests=1, cache_dir=inside)
    with pytest.raises(ValueError, match="outside the repository"):
        extended.Prober(interval=0, max_requests=1, cache_dir=extended.REPO_ROOT)


def test_a_cache_dir_outside_the_repository_is_accepted(tmp_path):
    extended.Prober(interval=0, max_requests=1, cache_dir=tmp_path)


def test_the_cli_reports_a_repo_cache_dir_as_a_usage_error(monkeypatch, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        ["x", "greenhouse", "acme", "--cache-dir", str(extended.REPO_ROOT / "docs")],
    )
    with pytest.raises(SystemExit) as raised:
        asyncio.run(extended.main())
    assert raised.value.code == 2
    assert "outside the repository" in capsys.readouterr().err


# --- sanity: the evidence on disk is the aggregate-only kind --------------------------


def test_committed_evidence_contains_no_job_text_or_secrets():
    evidence = Path(__file__).resolve().parents[1] / "docs" / "ats-validation" / "evidence"
    if not evidence.exists():
        pytest.skip("no evidence directory")
    markers = (
        "responsibilities",
        "qualifications",
        "equal opportunity",
        "api_key",
        "authorization:",
        "bearer ",
    )
    for path in evidence.iterdir():
        text = path.read_text().lower()
        assert not any(marker in text for marker in markers), path.name
        assert len(text) < 20_000, f"{path.name} is too large to be aggregate-only"


# --- the real SafeFetcher underneath: what stopping on 5xx really costs ---------------


def real_fetcher_prober(handler) -> extended.Prober:
    from app.net.fetcher import SafeFetcher
    from tests.mock_transport import StreamingMockTransport

    prober = extended.Prober(interval=0.0, max_requests=40, cache_dir=None)
    prober._fetcher = SafeFetcher(
        extended.CAPTURE_POLICY, transport=StreamingMockTransport(handler)
    )
    return prober


@pytest.mark.parametrize(
    ("status", "sent"), [(429, 1), (500, 1), (501, 1), (502, 3), (503, 3), (504, 3)]
)
async def test_pushback_stops_the_probe_and_every_request_actually_sent_is_counted(status, sent):
    """SafeFetcher retries 502/503/504 twice, immediately. The probe cannot
    prevent that, so it reports it truthfully instead of claiming one request."""
    from tests.mock_transport import streaming_response

    hits: list[float] = []

    def handler(request):
        hits.append(time.monotonic())
        return streaming_response(status)

    prober = real_fetcher_prober(handler)
    try:
        with pytest.raises(extended.StopProbe, match=str(status)):
            await get(prober, 1)
    finally:
        await prober._fetcher.aclose()
    assert len(hits) == sent
    assert prober.http_requests == sent  # what a rate-limit-conscious operator needs to know
    assert prober.requests == 1  # the logical fetch


async def test_the_request_cap_counts_real_requests_not_logical_fetches():
    from tests.mock_transport import streaming_response

    prober = real_fetcher_prober(lambda request: streaming_response(200, content=b'{"jobs": []}'))
    prober._max_requests = 2
    try:
        await get(prober, 1)
        await get(prober, 2)
        with pytest.raises(extended.StopProbe, match="request cap"):
            await get(prober, 3)
    finally:
        await prober._fetcher.aclose()
    assert prober.http_requests == 2


async def test_the_cap_cannot_be_hidden_behind_internal_retries():
    """One logical fetch that burned the whole cap on retries blocks the next."""
    from tests.mock_transport import streaming_response

    responses = [
        streaming_response(503),
        streaming_response(503),
        streaming_response(200, content=b"{}"),
    ]
    prober = real_fetcher_prober(lambda request: responses.pop(0))
    prober._max_requests = 3
    try:
        first = await get(prober, 1)  # two 503s are retried, the third attempt succeeds
        assert first.status == 200 and prober.http_requests == 3 and prober.requests == 1
        with pytest.raises(extended.StopProbe, match="request cap"):
            await get(prober, 2)
    finally:
        await prober._fetcher.aclose()


async def test_the_report_states_requests_actually_sent_not_just_logical_fetches(
    monkeypatch, capsys
):
    class Retrying(FakeProber):
        http_requests = 7  # e.g. SafeFetcher retried a flaky provider along the way

    monkeypatch.setattr(extended, "Prober", lambda **kw: Retrying(JobProvider.ASHBY, "ok"))
    monkeypatch.setattr(sys, "argv", ["x", "ashby", "acme", "--no-case-check"])
    await extended.main()
    report = json.loads(capsys.readouterr().out)
    assert report["requests_made"] == 7 and report["logical_fetches"] == 1
