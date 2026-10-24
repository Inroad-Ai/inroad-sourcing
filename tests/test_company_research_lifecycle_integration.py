"""End-to-end proof of the contract this PR establishes: request ->
sourcing API -> Postgres run -> Redis/arq -> sourcing worker -> run state
transition -> status API. The only thing faked is the Redis transport
itself (enqueue_job is captured instead of actually round-tripping
through a real Redis instance) - everything else (HTTP layer, service,
repository, real Postgres, the worker job function) runs for real. Faking
anything more than the queue transport here would prove nothing about the
actual lifecycle this PR is supposed to establish.

Every scenario mocks CompanyResearchService's transport: no test here
touches the network (tests/conftest.py refuses public DNS lookups). The
full-lifecycle test used to crawl the real stripe.com."""

from __future__ import annotations

from contextlib import asynccontextmanager
from uuid import UUID

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import get_db
from app.db import source_document as source_document_db
from app.jobs import research_company as research_company_module
from app.jobs.research_company import research_company
from app.main import app
from app.services import research_run as research_run_service
from app.services.company_research import CompanyResearchService
from app.services.extraction import CompanyExtractionService
from app.services.website_crawl import WebsiteCrawlService
from app.services.website_discovery import WebsiteDiscoveryService
from tests.fake_llm_provider import FakeStructuredLLMProvider
from tests.mock_transport import StreamingMockTransport, streaming_response
from tests.service_auth_helpers import allow_research_caller

pytestmark = pytest.mark.asyncio


class _CapturingPool:
    def __init__(self) -> None:
        self.enqueued: list[tuple[str, tuple]] = []

    async def enqueue_job(self, name: str, *args, **kwargs) -> None:
        self.enqueued.append((name, args))


def _patch_session_factory(monkeypatch, db_session) -> None:
    @asynccontextmanager
    async def fake_factory():
        yield db_session

    monkeypatch.setattr(research_company_module, "async_session_factory", fake_factory)


def _patch_llm_provider(monkeypatch) -> None:
    """The job always constructs AnthropicProvider() as an argument to
    CompanyResearchService(...), before that class's own __init__ (mocked
    or not) ever runs - so every test exercising the job needs this
    patched regardless of whether it also mocks the service's transport.
    No test in this suite calls a real LLM API."""
    monkeypatch.setattr(
        research_company_module, "AnthropicProvider", lambda **_: FakeStructuredLLMProvider()
    )


def _mock_company_research_transport(monkeypatch, transport: httpx.AsyncBaseTransport) -> None:
    _patch_llm_provider(monkeypatch)

    def fake_init(self, **kwargs):
        self._discovery = WebsiteDiscoveryService(transport=transport)
        self._crawl = WebsiteCrawlService(transport=transport)
        self._extraction = CompanyExtractionService(
            provider=FakeStructuredLLMProvider(),
            research_run_id=kwargs["research_run_id"],
        )

    monkeypatch.setattr(CompanyResearchService, "__init__", fake_init)


def _small_site(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/robots.txt":
        return streaming_response(
            200, content=b"User-agent: *\nAllow: /\n", headers={"content-type": "text/plain"}
        )
    if request.url.path == "/about":
        text = (
            b"<html><body><h1>About</h1><p>"
            + b"Stripe builds payments. " * 40
            + b"</p></body></html>"
        )
        return streaming_response(200, content=text, headers={"content-type": "text/html"})
    if request.url.path in ("", "/"):
        return streaming_response(
            200,
            content=b'<html><body><a href="/about">About</a><p>'
            + b"Payments. " * 50
            + b"</p></body></html>",
            headers={"content-type": "text/html"},
        )
    return streaming_response(404, content=b"", headers={"content-type": "text/html"})


async def test_full_lifecycle_pending_to_completed(db_session, monkeypatch):
    _mock_company_research_transport(monkeypatch, StreamingMockTransport(_small_site))

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    allow_research_caller(app.dependency_overrides)
    pool = _CapturingPool()
    monkeypatch.setattr(research_run_service, "get_redis_pool", lambda: pool)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                "/v1/company-research",
                json={"domain": "https://stripe.com/pricing", "request_id": "e2e-req-1"},
            )
            assert created.status_code == 202
            run_id = created.json()["id"]
            assert created.json()["status"] == "pending"

            # Run persisted in Postgres.
            pending = await client.get(f"/v1/company-research/{run_id}")
            assert pending.json()["status"] == "pending"

            # Job dispatch verified: the service enqueued exactly the run id.
            assert pool.enqueued == [("research_company", (run_id,))]

            # Worker executes the job it was handed. Only the session
            # factory is patched, same as every other job test, so the
            # worker runs against the same transaction as the API's request.
            _patch_session_factory(monkeypatch, db_session)

            await research_company({}, run_id)

            # Status API reflects the worker's transition.
            completed = await client.get(f"/v1/company-research/{run_id}")
            body = completed.json()
            assert body["status"] == "completed"
            assert body["started_at"] is not None
            assert body["completed_at"] is not None
            assert body["error"] is None
            assert body["crawl"] is not None
            assert body["crawl"]["document_count"] >= 1
    finally:
        app.dependency_overrides.clear()


async def test_lifecycle_with_site_blocked_by_robots_still_completes(db_session, monkeypatch):
    """A site whose robots.txt disallows everything is a real, meaningful
    (if low-yield) crawl outcome - zero source documents, completed status,
    not a failure (see app/services/company_research.py's §10 partial-
    failure semantics)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return streaming_response(
                200,
                content=b"User-agent: *\nDisallow: /\n",
                headers={"content-type": "text/plain"},
            )
        return streaming_response(
            200,
            content=b'<html><body><a href="/about">About</a></body></html>',
            headers={"content-type": "text/html"},
        )

    _mock_company_research_transport(monkeypatch, StreamingMockTransport(handler))

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    allow_research_caller(app.dependency_overrides)
    pool = _CapturingPool()
    monkeypatch.setattr(research_run_service, "get_redis_pool", lambda: pool)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                "/v1/company-research",
                json={"domain": "blocked-example.com", "request_id": "e2e-robots-blocked"},
            )
            run_id = created.json()["id"]

            _patch_session_factory(monkeypatch, db_session)

            await research_company({}, run_id)

            completed = await client.get(f"/v1/company-research/{run_id}")
            body = completed.json()

            assert body["status"] == "completed"
            assert body["crawl"]["document_count"] == 0
            assert body["crawl"]["stats"]["blocked_by_robots"] >= 1
    finally:
        app.dependency_overrides.clear()


async def test_arq_redelivery_does_not_duplicate_source_documents(db_session, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return streaming_response(404)
        return streaming_response(
            200,
            content=b"<html><body><p>hi</p></body></html>",
            headers={"content-type": "text/html"},
        )

    _mock_company_research_transport(monkeypatch, StreamingMockTransport(handler))

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    allow_research_caller(app.dependency_overrides)
    pool = _CapturingPool()
    monkeypatch.setattr(research_run_service, "get_redis_pool", lambda: pool)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                "/v1/company-research",
                json={"domain": "redelivery-example.com", "request_id": "e2e-redelivery"},
            )
            run_id = created.json()["id"]

            _patch_session_factory(monkeypatch, db_session)

            await research_company({}, run_id)
            # A redelivered/retried copy of the same job: claim_run no-ops
            # before CompanyResearchService ever runs again, so no second
            # round of source_documents should be inserted.
            await research_company({}, run_id)

            rows = await source_document_db.get_by_research_run_id(
                db_session, research_run_id=UUID(run_id)
            )
            assert len({r.normalized_url for r in rows}) == len(rows)
            assert len(rows) >= 1
    finally:
        app.dependency_overrides.clear()
