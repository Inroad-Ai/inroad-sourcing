"""HTTP layer for /v1/company-research: status codes, response shape,
idempotency over HTTP, and 404 for an unknown run. Uses the real
db_session through a dependency override, same pattern as the rest of
this suite - the router/service/db wiring is what's under test, not just
the service function in isolation."""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import get_db
from app.domain.website_crawl import CrawlStats, WebsiteCrawlResult
from app.domain.website_discovery import DiscoveryStats, WebsiteDiscoveryResult
from app.jobs import research_company as research_company_module
from app.main import app
from app.services import research_run as research_run_service
from app.services.company_research import CompanyResearchResult, CompanyResearchService

pytestmark = pytest.mark.asyncio


@pytest.fixture
def client(db_session, monkeypatch):
    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(research_run_service, "get_redis_pool", lambda: _FakePool())
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.clear()


class _FakePool:
    async def enqueue_job(self, *args, **kwargs) -> None:
        return None


async def test_create_returns_202_with_pending_run(client):
    async with client as c:
        response = await c.post(
            "/v1/company-research",
            json={"domain": "https://www.Stripe.com/pricing", "request_id": "api-req-1"},
        )

    assert response.status_code == 202
    body = response.json()
    assert body["domain"] == "stripe.com"
    assert body["status"] == "pending"
    assert body["request_id"] == "api-req-1"
    assert body["error"] is None
    uuid.UUID(body["id"])  # valid UUID


async def test_duplicate_request_id_returns_existing_run(client):
    async with client as c:
        first = await c.post(
            "/v1/company-research",
            json={"domain": "stripe.com", "request_id": "api-req-dup"},
        )
        second = await c.post(
            "/v1/company-research",
            json={"domain": "stripe.com", "request_id": "api-req-dup"},
        )

    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["id"] == second.json()["id"]


async def test_same_request_id_different_domain_returns_409(client):
    async with client as c:
        await c.post(
            "/v1/company-research",
            json={"domain": "stripe.com", "request_id": "api-req-conflict"},
        )
        conflict = await c.post(
            "/v1/company-research",
            json={"domain": "other.com", "request_id": "api-req-conflict"},
        )

    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "request_id_conflict"


async def test_invalid_domain_returns_422(client):
    async with client as c:
        response = await c.post(
            "/v1/company-research",
            json={"domain": "not a domain", "request_id": "api-req-invalid"},
        )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_domain"


async def test_get_unknown_run_returns_404(client):
    async with client as c:
        response = await c.get(f"/v1/company-research/{uuid.uuid4()}")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "research_run_not_found"


async def test_get_existing_run_returns_its_current_state(client):
    async with client as c:
        created = await c.post(
            "/v1/company-research",
            json={"domain": "stripe.com", "request_id": "api-req-get"},
        )
        run_id = created.json()["id"]

        fetched = await c.get(f"/v1/company-research/{run_id}")

    assert fetched.status_code == 200
    assert fetched.json()["id"] == run_id
    assert fetched.json()["status"] == "pending"


async def test_completed_run_response_includes_bounded_crawl_summary(
    client, db_session, monkeypatch
):
    """The crawl field must be present with the expected nested shape, and
    must NEVER include clean_text or any document body - the API response
    stays bounded regardless of how much text a crawl actually produced."""

    async def fake_run(self, domain: str) -> CompanyResearchResult:
        discovery = WebsiteDiscoveryResult(
            domain=domain,
            root_url=f"https://{domain}",
            pages=[],
            discovered_at=datetime.now(UTC),
            stats=DiscoveryStats(),
            warnings=[],
        )
        crawl = WebsiteCrawlResult(
            domain=domain,
            root_url=discovery.root_url,
            documents=[],
            started_at=datetime.now(UTC),
            completed_at=datetime.now(UTC),
            stats=CrawlStats(fetched_pages=3, planned_pages=3),
            warnings=[],
        )
        return CompanyResearchResult(discovery=discovery, crawl=crawl)

    monkeypatch.setattr(CompanyResearchService, "run", fake_run)

    @asynccontextmanager
    async def fake_factory():
        yield db_session

    monkeypatch.setattr(research_company_module, "async_session_factory", fake_factory)

    async with client as c:
        created = await c.post(
            "/v1/company-research",
            json={"domain": "stripe.com", "request_id": "api-req-crawl-summary"},
        )
        run_id = created.json()["id"]

        await research_company_module.research_company({}, run_id)

        fetched = await c.get(f"/v1/company-research/{run_id}")

    body = fetched.json()
    assert body["status"] == "completed"
    assert body["crawl"] is not None
    assert body["crawl"]["document_count"] == 0
    assert body["crawl"]["stats"]["fetched_pages"] == 3
    assert "warnings" in body["crawl"]

    raw_response_text = json.dumps(body)
    assert "clean_text" not in raw_response_text
