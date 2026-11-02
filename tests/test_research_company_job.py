"""app/jobs/research_company.py: the atomic claim, duplicate-delivery
no-op, success path, and failure path. The job opens its own session via
async_session_factory, so tests monkeypatch that to hand back the test's
own db_session instead of a real connection - same pattern as
inroad-api's match_companies job tests.

CompanyResearchService itself is monkeypatched here - this file tests the
job's claim/complete/fail lifecycle, not website discovery behavior, which
has its own test suite (tests/test_website_discovery_service.py etc)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest

from app.db import research_run as research_run_db
from app.domain.extraction import (
    EXTRACTION_SCHEMA_VERSION,
    CompanyExtractionResult,
    ExtractionStats,
)
from app.domain.research_outcomes import CLAIM_TTL
from app.domain.website_crawl import CrawlStats, WebsiteCrawlResult
from app.domain.website_discovery import (
    DiscoveryFailureReason,
    DiscoveryFatalError,
    DiscoveryStats,
    WebsiteDiscoveryResult,
)
from app.jobs import research_company as research_company_module
from app.services.company_research import CompanyResearchResult, CompanyResearchService
from tests.fake_llm_provider import FakeStructuredLLMProvider

pytestmark = pytest.mark.asyncio


def _patch_session_factory(monkeypatch, db_session) -> None:
    @asynccontextmanager
    async def fake_factory():
        yield db_session

    monkeypatch.setattr(research_company_module, "async_session_factory", fake_factory)


def _patch_llm_provider(monkeypatch) -> None:
    """CompanyResearchService.run is monkeypatched in these tests, but
    __init__ (and the job's AnthropicProvider() construction) still runs
    first - no test in this suite should construct a real provider or
    need ANTHROPIC_API_KEY set."""
    monkeypatch.setattr(
        research_company_module, "AnthropicProvider", lambda **_: FakeStructuredLLMProvider()
    )


def _fake_discovery_result(domain: str) -> WebsiteDiscoveryResult:
    return WebsiteDiscoveryResult(
        domain=domain,
        root_url=f"https://{domain}",
        pages=[],
        discovered_at=datetime.now(UTC),
        stats=DiscoveryStats(),
        warnings=[],
    )


def _fake_research_result(domain: str) -> CompanyResearchResult:
    discovery = _fake_discovery_result(domain)
    crawl = WebsiteCrawlResult(
        domain=domain,
        root_url=discovery.root_url,
        documents=[],
        started_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
        stats=CrawlStats(),
        warnings=[],
    )
    extraction = CompanyExtractionResult(
        facts=[],
        started_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
        stats=ExtractionStats(),
        warnings=[],
        schema_version=EXTRACTION_SCHEMA_VERSION,
    )
    return CompanyResearchResult(discovery=discovery, crawl=crawl, extraction=extraction)


async def test_job_claims_pending_run_and_completes_it(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    _patch_llm_provider(monkeypatch)
    run, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id="job-success", domain="stripe.com"
    )

    async def fake_run(self, domain: str, *, skip_extractors=frozenset()) -> CompanyResearchResult:
        return _fake_research_result(domain)

    monkeypatch.setattr(CompanyResearchService, "run", fake_run)

    await research_company_module.research_company({}, str(run.id))

    fetched = await research_run_db.get_by_id(db_session, run_id=run.id)
    assert fetched.status == "completed"
    assert fetched.started_at is not None
    assert fetched.completed_at is not None
    assert fetched.error_code is None
    assert fetched.discovery_result is not None
    assert fetched.discovery_result["domain"] == "stripe.com"
    assert fetched.crawl_summary is not None
    assert fetched.crawl_summary["document_count"] == 0
    assert fetched.extraction_summary is not None
    assert fetched.extraction_summary["fact_count"] == 0


async def test_job_no_ops_when_run_is_not_pending(db_session, monkeypatch):
    """The arq-retry/redelivery guarantee: a run that's already
    running/finished means this is a duplicate invocation, not a new
    request, and must not restart it."""
    _patch_session_factory(monkeypatch, db_session)
    run, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id="job-noop", domain="stripe.com"
    )
    # Already running under a live lease held by another worker.
    await research_run_db.claim_run(db_session, run_id=run.id, ttl=CLAIM_TTL, max_attempts=3)

    called = False

    async def unreachable(
        self, domain: str, *, skip_extractors=frozenset()
    ) -> CompanyResearchResult:
        nonlocal called
        called = True
        return _fake_research_result(domain)

    monkeypatch.setattr(CompanyResearchService, "run", unreachable)

    await research_company_module.research_company({}, str(run.id))

    assert called is False
    fetched = await research_run_db.get_by_id(db_session, run_id=run.id)
    assert fetched.status == "running"  # untouched, not reset or re-completed


async def test_job_no_ops_when_run_already_completed(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    run, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id="job-already-done", domain="stripe.com"
    )
    claim = await research_run_db.claim_run(
        db_session, run_id=run.id, ttl=CLAIM_TTL, max_attempts=3
    )
    await research_run_db.complete_run(
        db_session,
        claim=claim,
        discovery_result=None,
        crawl_summary=None,
        extraction_summary=None,
        jobs_summary=None,
    )

    # A redelivered copy of the same job after it already finished.
    await research_company_module.research_company({}, str(run.id))

    fetched = await research_run_db.get_by_id(db_session, run_id=run.id)
    assert fetched.status == "completed"


async def test_job_marks_run_failed_on_unexpected_exception(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    _patch_llm_provider(monkeypatch)
    run, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id="job-failure", domain="stripe.com"
    )

    async def boom(self, domain: str, *, skip_extractors=frozenset()) -> CompanyResearchResult:
        raise ValueError("secret internal detail that must not leak")

    monkeypatch.setattr(CompanyResearchService, "run", boom)

    with pytest.raises(ValueError):
        await research_company_module.research_company({}, str(run.id))

    fetched = await research_run_db.get_by_id(db_session, run_id=run.id)
    assert fetched.status == "failed"
    assert fetched.completed_at is not None
    assert fetched.error_code == "unexpected_error"
    # The public-facing error message must be generic, never the raw
    # exception text - that's an internal detail, logged but not persisted
    # to a field the status API exposes.
    assert "secret internal detail" not in (fetched.error_message or "")


async def test_job_marks_run_failed_on_discovery_fatal_error(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    _patch_llm_provider(monkeypatch)
    run, _ = await research_run_db.create_or_get_existing(
        db_session,
        caller_service="inroad-api",
        request_id="job-discovery-fatal",
        domain="unreachable.example",
    )

    async def fatal(self, domain: str, *, skip_extractors=frozenset()) -> CompanyResearchResult:
        raise DiscoveryFatalError(DiscoveryFailureReason.DNS_FAILURE, "could not resolve homepage")

    monkeypatch.setattr(CompanyResearchService, "run", fatal)

    with pytest.raises(DiscoveryFatalError):
        await research_company_module.research_company({}, str(run.id))

    fetched = await research_run_db.get_by_id(db_session, run_id=run.id)
    assert fetched.status == "failed"
    assert fetched.error_code == "discovery_failed"
    assert "could not resolve homepage" not in (fetched.error_message or "")
