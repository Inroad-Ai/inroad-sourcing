"""app/jobs/research_company.py: the atomic claim, duplicate-delivery
no-op, success path, and failure path. The job opens its own session via
async_session_factory, so tests monkeypatch that to hand back the test's
own db_session instead of a real connection - same pattern as
inroad-api's match_companies job tests."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

from app.db import research_run as research_run_db
from app.jobs import research_company as research_company_module

pytestmark = pytest.mark.asyncio


def _patch_session_factory(monkeypatch, db_session) -> None:
    @asynccontextmanager
    async def fake_factory():
        yield db_session

    monkeypatch.setattr(research_company_module, "async_session_factory", fake_factory)


async def test_job_claims_pending_run_and_completes_it(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    run, _ = await research_run_db.create_or_get_existing(
        db_session, request_id="job-success", domain="stripe.com"
    )

    await research_company_module.research_company({}, str(run.id))

    fetched = await research_run_db.get_by_id(db_session, run_id=run.id)
    assert fetched.status == "completed"
    assert fetched.started_at is not None
    assert fetched.completed_at is not None
    assert fetched.error_code is None


async def test_job_no_ops_when_run_is_not_pending(db_session, monkeypatch):
    """The arq-retry/redelivery guarantee: a run that's already
    running/finished means this is a duplicate invocation, not a new
    request, and must not restart it."""
    _patch_session_factory(monkeypatch, db_session)
    run, _ = await research_run_db.create_or_get_existing(
        db_session, request_id="job-noop", domain="stripe.com"
    )
    await research_run_db.claim_run(db_session, run_id=run.id)  # already running

    called = False

    async def unreachable():
        nonlocal called
        called = True

    monkeypatch.setattr(research_company_module, "_do_placeholder_work", unreachable)

    await research_company_module.research_company({}, str(run.id))

    assert called is False
    fetched = await research_run_db.get_by_id(db_session, run_id=run.id)
    assert fetched.status == "running"  # untouched, not reset or re-completed


async def test_job_no_ops_when_run_already_completed(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    run, _ = await research_run_db.create_or_get_existing(
        db_session, request_id="job-already-done", domain="stripe.com"
    )
    await research_run_db.claim_run(db_session, run_id=run.id)
    await research_run_db.mark_completed(db_session, run_id=run.id)

    # A redelivered copy of the same job after it already finished.
    await research_company_module.research_company({}, str(run.id))

    fetched = await research_run_db.get_by_id(db_session, run_id=run.id)
    assert fetched.status == "completed"


async def test_job_marks_run_failed_on_unexpected_exception(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    run, _ = await research_run_db.create_or_get_existing(
        db_session, request_id="job-failure", domain="stripe.com"
    )

    async def boom():
        raise ValueError("secret internal detail that must not leak")

    monkeypatch.setattr(research_company_module, "_do_placeholder_work", boom)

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
