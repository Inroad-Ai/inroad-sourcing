"""The arq job end to end with job ingestion enabled: real Postgres, the
real discovery -> crawl -> ATS pipeline over a mock transport, only the LLM
and the network faked. Proves the persistence-boundary contract: ingested
jobs survive a failed extraction, are reported on the run either way, never
fail an otherwise-healthy run, and are not duplicated by redelivery."""

from __future__ import annotations

from contextlib import asynccontextmanager
from uuid import UUID

import httpx
import pytest
from sqlalchemy import func, select

from app.core.service_auth import ServiceCaller, ServiceScope
from app.db import job_ingest as job_ingest_db
from app.db import research_run as research_run_db
from app.jobs import research_company as research_company_module
from app.models.domain_job_board import DomainJobBoard
from app.models.job_board_scan import JobBoardScan
from app.models.job_posting import JobPosting
from app.services import research_run as research_run_service
from app.services.company_research import CompanyResearchService
from app.services.extraction import CompanyExtractionService
from tests.ats_helpers import greenhouse_job, greenhouse_payload, json_response
from tests.fake_llm_provider import FakeStructuredLLMProvider
from tests.mock_transport import StreamingMockTransport, streaming_response

API = ServiceCaller("inroad-api", ServiceScope.RESEARCH_READ)

DOMAIN = "acme-test.com"
HTML = {"content-type": "text/html"}


class Site:
    """A fake company site that links its careers page to a Greenhouse
    board, plus the Greenhouse API. Records every request's host."""

    def __init__(self, *, careers_html: str | None = None, api=None) -> None:
        self.hosts: list[str] = []
        self.careers_html = careers_html or (
            '<html><body><a href="https://boards.greenhouse.io/acme">Open roles</a></body></html>'
        )
        self.api = api or (
            lambda: json_response(greenhouse_payload([greenhouse_job(1), greenhouse_job(2)]))
        )
        self.transport = StreamingMockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.hosts.append(request.url.host)
        if request.url.host == "boards-api.greenhouse.io":
            return self.api()
        if request.url.path == "/":
            return streaming_response(
                200,
                content=b'<html><body><a href="/careers">Careers</a></body></html>',
                headers=HTML,
            )
        if request.url.path == "/careers":
            return streaming_response(200, content=self.careers_html.encode(), headers=HTML)
        return streaming_response(404)

    @property
    def ats_requests(self) -> int:
        return self.hosts.count("boards-api.greenhouse.io")


@pytest.fixture
def wire(db_session, monkeypatch):
    """Patches the job's collaborators; returns a function binding a Site."""

    @asynccontextmanager
    async def fake_factory():
        yield db_session

    monkeypatch.setattr(research_company_module, "async_session_factory", fake_factory)
    monkeypatch.setattr(
        research_company_module, "AnthropicProvider", lambda **_: FakeStructuredLLMProvider()
    )

    # One shared test session cannot take a live progress write while a board
    # is being written; production opens a session per write.
    async def no_progress(claim, progress):
        return None

    monkeypatch.setattr(research_company_module, "_save_progress", no_progress)

    def bind(site: Site, *, enabled: bool = True) -> None:
        monkeypatch.setattr(research_company_module.settings, "job_ingestion_enabled", enabled)
        original_init = CompanyResearchService.__init__

        def init_with_transport(self, **kwargs):
            original_init(self, transport=site.transport, **kwargs)

        monkeypatch.setattr(CompanyResearchService, "__init__", init_with_transport)

    return bind


async def new_run(db, request_id: str) -> UUID:
    run, _ = await research_run_db.create_or_get_existing(
        db, caller_service="inroad-api", request_id=request_id, domain=DOMAIN
    )
    return run.id


async def count(db, model) -> int:
    return await db.scalar(select(func.count()).select_from(model))


async def test_jobs_are_ingested_persisted_and_reported_on_a_completed_run(db_session, wire):
    site = Site()
    wire(site)
    run_id = await new_run(db_session, "jobs-ok")

    await research_company_module.research_company({}, str(run_id))

    result = await research_run_service.get_research_run(db_session, caller=API, run_id=run_id)
    assert result.status.value == "completed"
    assert result.jobs is not None
    (board,) = result.jobs.boards
    assert (board.provider, board.token, board.persistence) == ("greenhouse", "acme", "applied")
    assert board.jobs_normalized == 2
    assert await count(db_session, JobPosting) == 2
    link = await db_session.scalar(select(DomainJobBoard))
    assert (link.domain, link.discovery_source) == (DOMAIN, "careers_page_link")
    assert link.discovered_from_url == f"https://{DOMAIN}/careers"
    assert site.ats_requests == 1


async def test_failed_extraction_after_successful_ingestion_keeps_jobs_and_reports_them(
    db_session, wire, monkeypatch
):
    site = Site()
    wire(site)

    async def boom(self, documents, *, skip=frozenset()):
        raise RuntimeError("llm exploded")

    monkeypatch.setattr(CompanyExtractionService, "extract", boom)
    run_id = await new_run(db_session, "jobs-then-extraction-fails")

    with pytest.raises(RuntimeError, match="llm exploded"):
        await research_company_module.research_company({}, str(run_id))

    run = await research_run_db.get_by_id(db_session, run_id=run_id)
    assert run.status == "failed" and run.error_code == "unexpected_error"
    assert "llm exploded" not in (run.error_message or "")
    # The jobs were committed anyway, and the failed run says so.
    assert await count(db_session, JobPosting) == 2
    assert run.jobs_summary is not None
    assert run.jobs_summary["boards"][0]["persistence"] == "applied"


async def test_ingestion_finishes_before_an_extraction_error_escapes(db_session, wire, monkeypatch):
    """The research service awaits its ingestion task in `finally`, so an
    extraction error can never cut ingestion short."""
    site = Site()
    wire(site)

    async def boom(self, documents, *, skip=frozenset()):
        raise RuntimeError("fail fast")

    monkeypatch.setattr(CompanyExtractionService, "extract", boom)
    run_id = await new_run(db_session, "ordering")
    with pytest.raises(RuntimeError):
        await research_company_module.research_company({}, str(run_id))

    assert site.ats_requests == 1
    assert await count(db_session, JobBoardScan) == 1


async def test_a_job_persistence_failure_never_fails_a_healthy_run(db_session, wire, monkeypatch):
    wire(Site())

    async def broken(*args, **kwargs):
        raise RuntimeError("jobs table on fire")

    monkeypatch.setattr(job_ingest_db, "apply_board_scan", broken)
    run_id = await new_run(db_session, "persist-fails")

    await research_company_module.research_company({}, str(run_id))

    result = await research_run_service.get_research_run(db_session, caller=API, run_id=run_id)
    assert result.status.value == "completed"
    assert result.jobs is not None and result.jobs.status == "failed"
    assert result.jobs.boards[0].persistence == "persist_failed"
    assert result.jobs.boards[0].persistence_error == "unexpected_error"
    assert "on fire" not in result.model_dump_json()
    assert await count(db_session, JobPosting) == 0


async def test_an_ats_outage_is_reported_without_failing_the_run(db_session, wire):
    wire(Site(api=lambda: streaming_response(503)))
    run_id = await new_run(db_session, "ats-down")

    await research_company_module.research_company({}, str(run_id))

    result = await research_run_service.get_research_run(db_session, caller=API, run_id=run_id)
    assert result.status.value == "completed"
    (board,) = result.jobs.boards
    assert (board.outcome, board.reason) == ("failed", "provider_unavailable")
    assert await count(db_session, JobPosting) == 0
    assert await count(db_session, DomainJobBoard) == 1  # the discovery is still a fact


async def test_unknown_token_is_reported_but_nothing_is_persisted(db_session, wire):
    wire(Site(api=lambda: streaming_response(404)))
    run_id = await new_run(db_session, "ats-404")

    await research_company_module.research_company({}, str(run_id))

    result = await research_run_service.get_research_run(db_session, caller=API, run_id=run_id)
    assert result.jobs.boards[0].reason == "board_not_found"
    assert result.jobs.boards[0].persistence == "not_recorded"
    assert await count(db_session, DomainJobBoard) == 0


async def test_redelivery_does_not_rescan_or_duplicate(db_session, wire):
    site = Site()
    wire(site)
    run_id = await new_run(db_session, "redelivery")

    await research_company_module.research_company({}, str(run_id))
    await research_company_module.research_company({}, str(run_id))  # arq redelivery

    assert site.ats_requests == 1
    assert await count(db_session, JobBoardScan) == 1
    assert await count(db_session, JobPosting) == 2


async def test_two_runs_for_the_same_domain_reuse_the_board_and_its_jobs(db_session, wire):
    site = Site()
    wire(site)
    for name in ("first", "second"):
        await research_company_module.research_company({}, str(await new_run(db_session, name)))

    assert await count(db_session, JobBoardScan) == 2
    assert await count(db_session, JobPosting) == 2  # stable records, not duplicates
    assert await count(db_session, DomainJobBoard) == 1


async def test_disabled_by_default_makes_no_ats_requests_and_writes_nothing(db_session, wire):
    site = Site()
    wire(site, enabled=False)
    run_id = await new_run(db_session, "disabled")

    await research_company_module.research_company({}, str(run_id))

    result = await research_run_service.get_research_run(db_session, caller=API, run_id=run_id)
    assert result.status.value == "completed" and result.jobs is None
    assert site.ats_requests == 0
    assert await count(db_session, JobPosting) == 0


async def test_no_ats_link_means_no_boards_and_a_no_boards_summary(db_session, wire):
    wire(Site(careers_html="<html><body><p>We are hiring, email us.</p></body></html>"))
    run_id = await new_run(db_session, "no-boards")

    await research_company_module.research_company({}, str(run_id))

    result = await research_run_service.get_research_run(db_session, caller=API, run_id=run_id)
    assert result.jobs is not None and result.jobs.status == "no_boards"


BAD_LINKS = '<a href="http://[::1">broken</a><a href="https://[also-bad/x">broken</a>'
CAREERS_WITH_BAD_LINKS = (
    f"<html><body>{BAD_LINKS}"
    '<a href="https://boards.greenhouse.io/acme">Open roles</a></body></html>'
)


async def test_malformed_hrefs_never_fail_a_run_with_ingestion_disabled(db_session, wire):
    """The reference scan runs in the crawl whether or not ingestion is on,
    so a hostile href must be harmless in both modes."""
    site = Site(careers_html=CAREERS_WITH_BAD_LINKS)
    wire(site, enabled=False)
    run_id = await new_run(db_session, "bad-href-disabled")

    await research_company_module.research_company({}, str(run_id))

    result = await research_run_service.get_research_run(db_session, caller=API, run_id=run_id)
    assert result.status.value == "completed" and result.jobs is None
    assert site.ats_requests == 0
    assert await count(db_session, JobPosting) == 0


async def test_malformed_hrefs_do_not_stop_the_valid_board_being_ingested(db_session, wire):
    site = Site(careers_html=CAREERS_WITH_BAD_LINKS)
    wire(site)
    run_id = await new_run(db_session, "bad-href-enabled")

    await research_company_module.research_company({}, str(run_id))

    result = await research_run_service.get_research_run(db_session, caller=API, run_id=run_id)
    assert result.status.value == "completed"
    assert [b.token for b in result.jobs.boards] == ["acme"]
    assert await count(db_session, JobPosting) == 2


async def test_a_third_party_board_linked_from_a_blog_is_not_ingested(db_session, wire):
    """A page the policy ignores must not cost an ATS request or create an
    association, even though it is crawled."""
    blog_html = '<html><body><a href="https://jobs.lever.co/some-other-company">x</a></body></html>'
    site = Site(careers_html='<html><body><p>Email us.</p><a href="/blog">Blog</a></body></html>')
    original = site._handle
    blog_fetches = 0

    def with_blog(request: httpx.Request) -> httpx.Response:
        nonlocal blog_fetches
        if request.url.path == "/blog":
            blog_fetches += 1
            return streaming_response(200, content=blog_html.encode(), headers=HTML)
        return original(request)

    site.transport = StreamingMockTransport(with_blog)
    wire(site)
    run_id = await new_run(db_session, "blog-link")

    await research_company_module.research_company({}, str(run_id))

    result = await research_run_service.get_research_run(db_session, caller=API, run_id=run_id)
    assert blog_fetches == 1  # the page really was crawled; the policy is what ignored it
    assert result.jobs is not None and result.jobs.status == "no_boards"
    assert "api.lever.co" not in site.hosts
    assert await count(db_session, DomainJobBoard) == 0
