"""app/services/research_run.py: normalization, idempotency (including the
request_id/domain conflict case), and dispatch-failure handling. Hits a
real Postgres (db_session, see conftest) since the idempotency guarantee
is backed by a DB UNIQUE constraint, not Python-level locking - mocking
the database here would prove nothing about the actual guarantee."""

from __future__ import annotations

import pytest

from app.core.errors import AppError
from app.core.service_auth import ServiceCaller, ServiceScope
from app.db import research_run as research_run_db
from app.services import research_run as research_run_service

pytestmark = pytest.mark.asyncio

API = ServiceCaller("inroad-api", ServiceScope.RESEARCH_COLLECT)


async def test_creates_a_pending_run(db_session, monkeypatch):
    monkeypatch.setattr(research_run_service, "get_redis_pool", lambda: _FakePool([]))

    result = await research_run_service.start_research_run(
        db_session, caller=API, domain="https://www.Stripe.com/pricing", request_id="req-1"
    )

    assert result.domain == "stripe.com"
    assert result.status == "pending"
    assert result.request_id == "req-1"
    assert result.error is None


async def test_rejects_invalid_domain(db_session):
    with pytest.raises(AppError) as exc_info:
        await research_run_service.start_research_run(
            db_session, caller=API, domain="not a domain", request_id="req-invalid"
        )

    assert exc_info.value.code == "invalid_domain"
    assert exc_info.value.status_code == 422


async def test_same_request_id_and_domain_returns_existing_run(db_session, monkeypatch):
    enqueued: list[str] = []
    monkeypatch.setattr(
        research_run_service,
        "get_redis_pool",
        lambda: _FakePool(enqueued),
    )

    first = await research_run_service.start_research_run(
        db_session, caller=API, domain="stripe.com", request_id="req-dup"
    )
    second = await research_run_service.start_research_run(
        db_session, caller=API, domain="https://stripe.com/", request_id="req-dup"
    )

    assert first.id == second.id
    assert len(enqueued) == 1  # not enqueued twice

    runs = await research_run_db.get_by_request_id(
        db_session, caller_service="inroad-api", request_id="req-dup"
    )
    assert runs is not None


async def test_same_request_id_different_domain_is_a_conflict(db_session, monkeypatch):
    monkeypatch.setattr(research_run_service, "get_redis_pool", lambda: _FakePool([]))

    await research_run_service.start_research_run(
        db_session, caller=API, domain="stripe.com", request_id="req-conflict"
    )

    with pytest.raises(AppError) as exc_info:
        await research_run_service.start_research_run(
            db_session, caller=API, domain="other.com", request_id="req-conflict"
        )

    assert exc_info.value.code == "request_id_conflict"
    assert exc_info.value.status_code == 409


async def test_get_research_run_returns_result(db_session, monkeypatch):
    monkeypatch.setattr(research_run_service, "get_redis_pool", lambda: _FakePool([]))

    created = await research_run_service.start_research_run(
        db_session, caller=API, domain="stripe.com", request_id="req-get"
    )

    fetched = await research_run_service.get_research_run(db_session, caller=API, run_id=created.id)

    assert fetched.id == created.id
    assert fetched.domain == "stripe.com"


async def test_get_research_run_raises_404_for_unknown_id(db_session):
    import uuid

    with pytest.raises(AppError) as exc_info:
        await research_run_service.get_research_run(db_session, caller=API, run_id=uuid.uuid4())

    assert exc_info.value.status_code == 404


async def test_dispatch_failure_marks_run_failed_instead_of_leaving_it_pending(
    db_session, monkeypatch
):
    """DB row created, Redis enqueue fails: the run must not sit pending
    forever with no explanation (see services/research_run.py)."""

    class BrokenPool:
        async def enqueue_job(self, *args, **kwargs):
            raise ConnectionError("redis unreachable")

    monkeypatch.setattr(research_run_service, "get_redis_pool", lambda: BrokenPool())

    result = await research_run_service.start_research_run(
        db_session, caller=API, domain="stripe.com", request_id="req-dispatch-fail"
    )

    assert result.status == "failed"
    assert result.error is not None
    assert result.error.code == "dispatch_failed"


class _FakePool:
    def __init__(self, enqueued: list[str]) -> None:
        self._enqueued = enqueued

    async def enqueue_job(self, name: str, *args, **kwargs) -> None:
        self._enqueued.append(name)
