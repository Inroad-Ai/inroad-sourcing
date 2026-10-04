"""Full lifecycle: discovery -> crawl -> extraction -> facts -> evidence
-> Postgres -> API summary, with a deterministic fake company site and a
deterministic fake LLM provider - no real network, no real LLM call.
Matches the PR brief's own §45 fixture shape (about/products/engineering/
careers/leadership pages each asserting one expected, evidence-backed
fact)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from uuid import UUID

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.database import get_db
from app.db import research_run as research_run_db
from app.extraction.schemas import (
    CompanyProfileExtraction,
    CompanyProfileFact,
    EngineeringExtraction,
    EngineeringFact,
    EvidenceQuote,
    HiringExtraction,
    HiringFact,
    LeaderCandidate,
    LeadershipExtraction,
    ProductCandidate,
    ProductExtraction,
)
from app.jobs import research_company as research_company_module
from app.jobs.research_company import research_company
from app.main import app
from app.models.evidence_excerpt import EvidenceExcerpt
from app.models.structured_fact import StructuredFact
from app.services import research_run as research_run_service
from app.services.company_research import CompanyResearchService
from app.services.extraction import CompanyExtractionService
from app.services.website_crawl import WebsiteCrawlService
from app.services.website_discovery import WebsiteDiscoveryService
from tests.fake_llm_provider import FakeStructuredLLMProvider
from tests.mock_transport import StreamingMockTransport, streaming_response

pytestmark = pytest.mark.asyncio


_ABOUT_TEXT = (
    "Acme builds payment infrastructure for online businesses. "
    "We help companies of every size accept payments online and grow "
    "their revenue with modern financial tooling built for developers. "
    "Acme was founded to make internet commerce easier for everyone, "
    "and today powers checkout flows for thousands of merchants."
)
_PRODUCTS_TEXT = (
    "Acme Payments allows businesses to accept online payments quickly "
    "and securely, with built-in fraud protection and multi-currency "
    "support for merchants operating around the world. Acme Payments "
    "integrates directly into any checkout flow in just a few lines of "
    "code and scales automatically as transaction volume grows."
)
_ENGINEERING_TEXT = (
    "Our backend services are written in Go. We run a service-oriented "
    "architecture deployed across multiple regions for high availability "
    "and use Go for all new backend services going forward. Our "
    "engineering team values simplicity, strong typing, and operational "
    "excellence when building new infrastructure components."
)
_CAREERS_TEXT = (
    "We are hiring engineers in London and support hybrid work for every "
    "open engineering role on our team as we continue to grow our "
    "platform and expand into new markets this year. We offer "
    "competitive compensation, flexible schedules, and a collaborative "
    "culture built around shipping real value to customers quickly."
)
_LEADERSHIP_TEXT = (
    "Jane Smith, Chief Executive Officer, leads the company's strategy "
    "and vision, working closely with the executive team to grow the "
    "business and serve customers around the world every day. Jane "
    "previously led engineering teams at several other technology "
    "companies before joining Acme to build its platform from scratch."
)


def _html(body: str) -> bytes:
    return f"<html><body><p>{body}</p></body></html>".encode()


def _site_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/robots.txt":
        return streaming_response(404)
    if path == "/":
        return streaming_response(
            200,
            content=b"<html><body>"
            b'<a href="/about">About</a>'
            b'<a href="/products">Products</a>'
            b'<a href="/engineering">Engineering</a>'
            b'<a href="/careers">Careers</a>'
            b'<a href="/leadership">Leadership</a>'
            b"</body></html>",
            headers={"content-type": "text/html"},
        )
    pages = {
        "/about": _ABOUT_TEXT,
        "/products": _PRODUCTS_TEXT,
        "/engineering": _ENGINEERING_TEXT,
        "/careers": _CAREERS_TEXT,
        "/leadership": _LEADERSHIP_TEXT,
    }
    if path in pages:
        return streaming_response(
            200, content=_html(pages[path]), headers={"content-type": "text/html"}
        )
    return streaming_response(404)


def _fake_provider() -> FakeStructuredLLMProvider:
    def handler(system_prompt, source_data, schema):
        if schema is CompanyProfileExtraction and "payment infrastructure" in source_data:
            return CompanyProfileExtraction(
                facts=[
                    CompanyProfileFact(
                        fact_type="company_description",
                        text="Acme builds payment infrastructure for online businesses.",
                        evidence=[
                            EvidenceQuote(
                                quote="Acme builds payment infrastructure for online businesses."
                            )
                        ],
                    )
                ]
            )
        if schema is ProductExtraction and "Acme Payments" in source_data:
            return ProductExtraction(
                products=[
                    ProductCandidate(
                        name="Acme Payments",
                        description="Allows businesses to accept online payments.",
                        evidence=[
                            EvidenceQuote(
                                quote="Acme Payments allows businesses to accept online payments"
                            )
                        ],
                    )
                ]
            )
        if schema is EngineeringExtraction and "written in Go" in source_data:
            return EngineeringExtraction(
                facts=[
                    EngineeringFact(
                        fact_type="technology",
                        text="Go",
                        evidence=[EvidenceQuote(quote="backend services are written in Go")],
                    )
                ]
            )
        if schema is HiringExtraction and "hiring engineers" in source_data:
            return HiringExtraction(
                facts=[
                    HiringFact(
                        fact_type="hiring_area",
                        text="engineering, London",
                        evidence=[EvidenceQuote(quote="hiring engineers in London")],
                    )
                ]
            )
        if schema is LeadershipExtraction and "Jane Smith" in source_data:
            return LeadershipExtraction(
                leaders=[
                    LeaderCandidate(
                        name="Jane Smith",
                        title="Chief Executive Officer",
                        evidence=[EvidenceQuote(quote="Jane Smith, Chief Executive Officer")],
                    )
                ]
            )
        return schema()

    return FakeStructuredLLMProvider(handler=handler)


def _mock_transport(monkeypatch, transport: httpx.AsyncBaseTransport) -> None:
    monkeypatch.setattr(research_company_module, "AnthropicProvider", FakeStructuredLLMProvider)

    def fake_init(self, **kwargs):
        self._discovery = WebsiteDiscoveryService(transport=transport)
        self._crawl = WebsiteCrawlService(transport=transport)
        self._extraction = CompanyExtractionService(
            provider=_fake_provider(), research_run_id=kwargs["research_run_id"]
        )

    monkeypatch.setattr(CompanyResearchService, "__init__", fake_init)


class _CapturingPool:
    def __init__(self) -> None:
        self.enqueued: list[tuple[str, tuple]] = []

    async def enqueue_job(self, name: str, *args) -> None:
        self.enqueued.append((name, args))


def _patch_session_factory(monkeypatch, db_session) -> None:
    @asynccontextmanager
    async def fake_factory():
        yield db_session

    monkeypatch.setattr(research_company_module, "async_session_factory", fake_factory)


async def test_full_lifecycle_produces_evidence_backed_facts_for_every_category(
    db_session, monkeypatch
):
    _mock_transport(monkeypatch, StreamingMockTransport(_site_handler))

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    pool = _CapturingPool()
    monkeypatch.setattr(research_run_service, "get_redis_pool", lambda: pool)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                "/v1/company-research",
                json={"domain": "acme-fixture.com", "request_id": "lifecycle-full"},
            )
            run_id = created.json()["id"]

            _patch_session_factory(monkeypatch, db_session)
            await research_company({}, run_id)

            completed = await client.get(f"/v1/company-research/{run_id}")
            body = completed.json()
    finally:
        app.dependency_overrides.clear()

    assert body["status"] == "completed"
    assert body["crawl"]["document_count"] >= 5
    assert body["extraction"]["fact_count"] >= 5

    run = await research_run_db.get_by_id(db_session, run_id=UUID(run_id))
    facts_result = await db_session.execute(
        select(StructuredFact).where(StructuredFact.research_run_id == run.id)
    )
    facts = facts_result.scalars().all()
    fact_types = {f.fact_type for f in facts}
    assert "company_description" in fact_types
    assert "product" in fact_types
    assert "technology" in fact_types
    assert "hiring_area" in fact_types
    assert "leader" in fact_types

    for fact in facts:
        evidence_result = await db_session.execute(
            select(EvidenceExcerpt).where(EvidenceExcerpt.fact_id == fact.id)
        )
        assert len(evidence_result.scalars().all()) >= 1


async def test_no_source_documents_means_zero_llm_calls_and_zero_facts(db_session, monkeypatch):
    """Per the partial-failure semantics this PR establishes: zero source
    documents is a completed extraction with zero facts, not a failure,
    and no LLM call should ever occur."""

    def blocked_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return streaming_response(
                200,
                content=b"User-agent: *\nDisallow: /\n",
                headers={"content-type": "text/plain"},
            )
        return streaming_response(
            200, content=b"<html></html>", headers={"content-type": "text/html"}
        )

    provider = _fake_provider()
    monkeypatch.setattr(research_company_module, "AnthropicProvider", FakeStructuredLLMProvider)

    def fake_init(self, **kwargs):
        self._discovery = WebsiteDiscoveryService(transport=StreamingMockTransport(blocked_handler))
        self._crawl = WebsiteCrawlService(transport=StreamingMockTransport(blocked_handler))
        self._extraction = CompanyExtractionService(
            provider=provider, research_run_id=kwargs["research_run_id"]
        )

    monkeypatch.setattr(CompanyResearchService, "__init__", fake_init)

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    pool = _CapturingPool()
    monkeypatch.setattr(research_run_service, "get_redis_pool", lambda: pool)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                "/v1/company-research",
                json={"domain": "blocked-fixture.com", "request_id": "lifecycle-no-docs"},
            )
            run_id = created.json()["id"]

            _patch_session_factory(monkeypatch, db_session)
            await research_company({}, run_id)

            completed = await client.get(f"/v1/company-research/{run_id}")
            body = completed.json()
    finally:
        app.dependency_overrides.clear()

    assert body["status"] == "completed"
    assert body["crawl"]["document_count"] == 0
    assert body["extraction"]["fact_count"] == 0
    assert len(provider.calls) == 0
