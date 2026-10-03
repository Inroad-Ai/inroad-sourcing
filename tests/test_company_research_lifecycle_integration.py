"""End-to-end proof of the contract this PR establishes: request ->
sourcing API -> Postgres run -> Redis/arq -> sourcing worker -> run state
transition -> status API. The only thing faked is the Redis transport
itself (enqueue_job is captured instead of actually round-tripping
through a real Redis instance) - everything else (HTTP layer, service,
repository, real Postgres, the worker job function) runs for real. Faking
anything more than the queue transport here would prove nothing about the
actual lifecycle this PR is supposed to establish."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import get_db
from app.jobs import research_company as research_company_module
from app.jobs.research_company import research_company
from app.main import app
from app.services import research_run as research_run_service

pytestmark = pytest.mark.asyncio


class _CapturingPool:
    def __init__(self) -> None:
        self.enqueued: list[tuple[str, tuple]] = []

    async def enqueue_job(self, name: str, *args) -> None:
        self.enqueued.append((name, args))


async def test_full_lifecycle_pending_to_completed(db_session, monkeypatch):
    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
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
            @asynccontextmanager
            async def fake_factory():
                yield db_session

            monkeypatch.setattr(research_company_module, "async_session_factory", fake_factory)

            await research_company({}, run_id)

            # Status API reflects the worker's transition.
            completed = await client.get(f"/v1/company-research/{run_id}")
            body = completed.json()
            assert body["status"] == "completed"
            assert body["started_at"] is not None
            assert body["completed_at"] is not None
            assert body["error"] is None
    finally:
        app.dependency_overrides.clear()
