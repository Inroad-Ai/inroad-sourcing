"""SBIR/STTR intake: the pure parser, the weekly service over a mock
transport (no real network), the lead's stored domain and the cron wiring."""

from __future__ import annotations

import json
import uuid
from datetime import date

import httpx

from app.core.settings import settings
from app.db import register_discoveries as register_db
from app.discovery import sbir
from app.domain.job_board import JobBoardPolicy
from app.domain.olostep import SearchHit
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.domain.register_processing import Lead, RegisterProcessingPolicy
from app.jobs import sbir_intake as job
from app.jobs import worker
from app.jobs.register_common import API_POLICY
from app.net.fetcher import SafeFetcher
from app.services import register_processing, sbir_intake
from app.services.register_intake import REQUEST_DELAY_SECONDS, IntakeOutcome
from tests.mock_transport import StreamingMockTransport, streaming_response

JSON = {"content-type": "application/json"}
TODAY = date(2026, 11, 25)


def _award(n: int = 1, **over) -> dict:
    base = {
        "firm": f"Acme AI {n} Inc",
        "agency": "NSF",
        "contract": f"2345{n:03d}",
        "phase": "Phase I",
        "award_amount": 275000,
        "award_title": "AI-Powered Drug Discovery Platform",
        "abstract": "We build a platform.",
        "pi_name": "Jane Doe",
        "pi_email": "jane@secret.example",
        "pi_phone": "555-0100",
        "poc_email": "poc@secret.example",
        "number_employees": 12,
        "company_url": f"https://acme-ai-{n}.com",
        "city": "San Francisco",
        "state": "CA",
        "proposal_award_date": "2026-10-15",
        "award_year": 2026,
    }
    return {**base, **over}


def _body(*awards: dict) -> bytes:
    return json.dumps(list(awards)).encode()


class _Store:
    def __init__(self) -> None:
        self.entries: list[RegisterEntry] = []

    async def __call__(self, entries: list[RegisterEntry]) -> int:
        self.entries = entries
        return len(entries)


class _Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def _fetcher(handler) -> SafeFetcher:
    return SafeFetcher(API_POLICY, transport=StreamingMockTransport(handler))


def _ok(*awards: dict) -> httpx.Response:
    return streaming_response(200, content=_body(*awards), headers=JSON)


async def _run(handler, *, today=TODAY, policy: JobBoardPolicy = API_POLICY):
    store, sleeps = _Store(), _Sleeps()
    outcome = await sbir_intake.run(
        fetcher=_fetcher(handler), policy=policy, store=store, today=today, sleep=sleeps
    )
    return outcome, store, sleeps


# --- parser ---------------------------------------------------------------


def test_url_has_keyword_year_and_paging():
    url = sbir.build_url("machine learning", 2026, 200)
    assert url.startswith(sbir.AWARDS_URL)
    assert "keyword=machine+learning" in url and "year=2026" in url
    assert "rows=100" in url and "start=200" in url


def test_parse_reads_the_fields_we_keep():
    [award] = sbir.parse_awards(_body(_award()))
    assert award.award_id == "NSF:2345001"
    assert award.firm == "Acme AI 1 Inc" and award.state == "CA"
    assert award.domain == "acme-ai-1.com" and award.phase == "Phase I"
    assert award.amount == 275000.0 and award.employees == 12
    assert award.award_date == date(2026, 10, 15) and award.pi_name == "Jane Doe"


def test_only_phase_one_and_two_are_kept():
    body = _body(
        _award(1, phase="Phase I"),
        _award(2, phase="Phase II"),
        _award(3, phase="Phase III"),
        _award(4, phase=None),
    )
    assert [a.award_id for a in sbir.parse_awards(body)] == ["NSF:2345001", "NSF:2345002"]


def test_the_domain_is_cleaned_from_any_url_shape():
    def domain(url):
        return sbir.parse_awards(_body(_award(company_url=url)))[0].domain

    assert domain("https://www.acme-ai.com/about") == "acme-ai.com"
    assert domain("acme-ai.com") == "acme-ai.com"
    assert domain("www.acme-ai.com") == "acme-ai.com"
    assert domain("https://linkedin.com/company/acme") is None
    assert domain("not a url") is None
    assert domain("") is None
    assert domain(None) is None


def test_an_award_with_no_site_is_still_a_lead():
    [award] = sbir.parse_awards(_body(_award(company_url=None)))
    assert award.domain is None and award.company_url is None


def test_rows_missing_a_firm_or_an_id_are_skipped():
    body = _body(_award(1, firm=""), _award(2, contract=None, agency_tracking_number=None), "junk")
    assert sbir.parse_awards(body) == []


def test_the_tracking_number_stands_in_for_a_missing_contract():
    [award] = sbir.parse_awards(_body(_award(contract=None, agency_tracking_number="T-9")))
    assert award.award_id == "NSF:T-9"


def test_messy_numbers_and_dates_do_not_break_parsing():
    [award] = sbir.parse_awards(
        _body(
            _award(
                award_amount="$275,000.00",
                number_employees="12",
                proposal_award_date="10/15/2026",
            )
        )
    )
    assert award.amount == 275000.0 and award.employees == 12
    assert award.award_date == date(2026, 10, 15)
    [bad] = sbir.parse_awards(
        _body(_award(award_amount="n/a", number_employees=True, proposal_award_date="soon"))
    )
    assert bad.amount is None and bad.employees is None and bad.award_date is None


def test_a_long_abstract_is_cut():
    [award] = sbir.parse_awards(_body(_award(abstract="x" * 5000)))
    assert len(award.abstract or "") == 2000


def test_an_empty_list_is_fine_and_a_wrapped_list_is_read():
    assert sbir.parse_awards(b"[]") == []
    wrapped = json.dumps({"results": [_award()]}).encode()
    assert len(sbir.parse_awards(wrapped)) == 1


def test_an_unexpected_body_is_rejected():
    for body in (b"<html>maintenance</html>", b'"text"', b'{"error": "x"}', b"null"):
        try:
            sbir.parse_awards(body)
        except sbir.SbirParseError:
            continue
        raise AssertionError(f"accepted {body!r}")


# --- entry mapping --------------------------------------------------------


def test_the_entry_carries_the_domain_and_no_contact_details():
    [award] = sbir.parse_awards(_body(_award()))
    entry = sbir_intake.to_entry(award, "software")
    assert entry.source == RegisterSource.SBIR == "sbir"
    assert entry.external_id == "NSF:2345001" and entry.company_name == "Acme AI 1 Inc"
    assert entry.country == "US" and entry.region == "CA" and entry.industry_hint == "software"
    assert entry.domain == "acme-ai-1.com"
    assert entry.raw_data["agency"] == "NSF" and entry.raw_data["phase"] == "Phase I"
    assert entry.raw_data["amount"] == 275000.0 and entry.raw_data["pi_name"] == "Jane Doe"
    assert entry.raw_data["employee_count"] == 12
    assert entry.raw_data["company_url"] == "https://acme-ai-1.com"
    flat = json.dumps(entry.raw_data)
    assert "secret.example" not in flat and "555-0100" not in flat


# --- intake service -------------------------------------------------------


async def test_intake_stores_recent_awards_once_across_keywords():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _ok(_award(1), _award(2, phase="Phase III"))

    outcome, store, _ = await _run(handler)
    assert [e.external_id for e in store.entries] == ["NSF:2345001"]
    assert store.entries[0].industry_hint == sbir.TECH_KEYWORDS[0]
    assert outcome == IntakeOutcome(requests=7, failed=0, found=1, stored=1)
    assert {r.url.host for r in seen} == {sbir.SBIR_HOST}
    assert [r.url.params["keyword"] for r in seen] == list(sbir.TECH_KEYWORDS)
    assert all(r.url.params["year"] == "2026" for r in seen)


async def test_intake_drops_awards_older_than_the_window_and_stops_paging():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        page = [_award(i) for i in range(1, sbir.PAGE_ROWS)]
        return _ok(*page, _award(999, proposal_award_date="2026-03-01"))

    outcome, store, _ = await _run(handler)
    assert len(seen) == len(sbir.TECH_KEYWORDS)
    assert "NSF:2345999" not in {e.external_id for e in store.entries}
    assert outcome.found == sbir.PAGE_ROWS - 1


async def test_intake_pages_on_a_full_recent_page_up_to_the_cap():
    starts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["keyword"] != sbir.TECH_KEYWORDS[0]:
            return _ok()
        starts.append(request.url.params["start"])
        base = len(starts) * 1000
        return _ok(*[_award(base + i) for i in range(sbir.PAGE_ROWS)])

    outcome, _, _ = await _run(handler)
    assert starts == ["0", "100", "200"]
    assert outcome.requests == sbir_intake.MAX_PAGES + len(sbir.TECH_KEYWORDS) - 1
    assert outcome.found == sbir_intake.MAX_PAGES * sbir.PAGE_ROWS


async def test_a_window_across_new_year_asks_for_both_years():
    years: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        years.append((request.url.params["keyword"], request.url.params["year"]))
        return _ok()

    outcome, _, _ = await _run(handler, today=date(2027, 1, 10))
    assert outcome.requests == 2 * len(sbir.TECH_KEYWORDS)
    assert years[:2] == [(sbir.TECH_KEYWORDS[0], "2027"), (sbir.TECH_KEYWORDS[0], "2026")]


async def test_a_failing_keyword_does_not_stop_the_others():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["keyword"] == "software":
            return streaming_response(503, content=b"down", headers=JSON)
        if request.url.params["keyword"] == "SaaS":
            return streaming_response(200, content=b"<html>maintenance</html>", headers=JSON)
        return _ok(_award(1))

    outcome, store, _ = await _run(handler)
    assert outcome.failed == 2 and outcome.requests == len(sbir.TECH_KEYWORDS)
    assert [e.external_id for e in store.entries] == ["NSF:2345001"]


async def test_nothing_is_stored_when_nothing_is_found():
    outcome, store, _ = await _run(lambda request: _ok())
    assert outcome == IntakeOutcome(requests=7, failed=0, found=0, stored=0)
    assert store.entries == []


async def test_requests_are_spaced_out_and_within_the_budget():
    _, _, sleeps = await _run(lambda request: _ok())
    assert sleeps.calls == [REQUEST_DELAY_SECONDS] * (len(sbir.TECH_KEYWORDS) - 1)
    worst = len(sbir.TECH_KEYWORDS) * 2 * sbir_intake.MAX_PAGES
    assert worst <= API_POLICY.max_total_requests


async def test_the_request_budget_ends_the_run_without_a_crash():
    tight = JobBoardPolicy(**{**API_POLICY.__dict__, "max_total_requests": 2})
    outcome, store, _ = await _run(lambda request: _ok(_award(1)), policy=tight)
    assert outcome.requests == 2 and outcome.failed == 1
    assert [e.external_id for e in store.entries] == ["NSF:2345001"]


# --- storing and processing -----------------------------------------------


async def test_the_domain_is_stored_and_the_lead_is_in_the_feed(db_session):
    [award] = sbir.parse_awards(_body(_award()))
    entry = sbir_intake.to_entry(award, "software")
    no_site = sbir_intake.to_entry(sbir.parse_awards(_body(_award(2, company_url=None)))[0], "x")
    assert await register_db.insert_batch(db_session, [entry, no_site]) == 2
    assert await register_db.insert_batch(db_session, [entry]) == 0

    claimed = await register_db.claim_unprocessed(db_session, "sbir", 10)
    assert {r.external_id: r.domain for r in claimed} == {
        "NSF:2345001": "acme-ai-1.com",
        "NSF:2345002": None,
    }
    assert all(r.processed is False for r in claimed)
    feed = await register_db.feed(
        db_session, source="sbir", since=claimed[0].discovered_at.replace(year=2000), limit=10
    )
    assert [r.domain for r in feed] == ["acme-ai-1.com"]


class _NoSearch:
    def __init__(self) -> None:
        self.queries: list[str] = []

    async def search(self, query: str) -> list[SearchHit]:
        self.queries.append(query)
        return []


async def test_a_lead_with_a_domain_skips_the_name_search():
    marked: dict[uuid.UUID, str | None] = {}
    researched: list[str] = []

    async def mark(lead: Lead, domain: str | None) -> None:
        marked[lead.id] = domain

    async def research(lead: Lead, domain: str) -> None:
        researched.append(domain)

    known = Lead(id=uuid.uuid4(), name="Acme AI", country="US", domain="acme-ai.com")
    unknown = Lead(id=uuid.uuid4(), name="Beta Labs", country="US")
    search = _NoSearch()
    outcome = await register_processing.run(
        [known, unknown],
        search=search,
        fetcher=_fetcher(lambda request: streaming_response(404, content=b"", headers=JSON)),
        fetch_policy=API_POLICY,
        policy=RegisterProcessingPolicy(),
        mark=mark,
        research=research,
    )
    assert marked == {known.id: "acme-ai.com", unknown.id: None}
    assert researched == ["acme-ai.com"]
    assert search.queries == ['"Beta Labs" official website']
    assert outcome.counts == {"research_started": 1, "no_domain": 1}


# --- cron -----------------------------------------------------------------


def test_the_cron_runs_weekly_on_wednesday_at_four():
    cron_job = job.cron_job()
    assert cron_job.job_id == "sbir-intake"
    assert cron_job.weekday == {2} and cron_job.hour == {4} and cron_job.minute == {0}
    assert cron_job.unique is True and cron_job.run_at_startup is False
    assert "sbir-intake" in {c.job_id for c in worker.WorkerSettings.cron_jobs}


async def test_the_job_does_nothing_while_the_flag_is_off(monkeypatch):
    async def boom(**_):
        raise AssertionError("ran while disabled")

    monkeypatch.setattr(job.sbir_intake, "run", boom)
    assert settings.sbir_intake_enabled is False
    await job.sbir_intake_job({})


async def test_the_job_runs_the_intake_when_enabled(monkeypatch):
    calls: list[dict] = []

    async def fake_run(**kwargs):
        calls.append(kwargs)
        return IntakeOutcome(requests=1, found=2, stored=2)

    monkeypatch.setattr(settings, "sbir_intake_enabled", True)
    monkeypatch.setattr(job.sbir_intake, "run", fake_run)
    await job.sbir_intake_job({})
    assert len(calls) == 1 and calls[0]["policy"] is API_POLICY
