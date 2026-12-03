"""Live progress of a research run: reported step by step, never at the
cost of the research, and only by the worker still holding the run."""

from __future__ import annotations

import uuid

from app.db import research_run as research_run_db
from app.domain.research_outcomes import CLAIM_TTL, MAX_ATTEMPTS
from app.services.company_research import CompanyResearchService
from tests.test_research_ownership import API, client, create, pool  # noqa: F401


def _service(report) -> CompanyResearchService:
    service = CompanyResearchService.__new__(CompanyResearchService)
    service._report = report
    service._progress = {}
    return service


async def test_steps_are_reported_merged_with_their_counts():
    seen = []

    async def report(progress):
        seen.append(progress)

    service = _service(report)
    await service._step("site", "running")
    await service._step("site", "done", 8)
    await service._step("jobs", "running")

    assert seen[-1] == {"site": {"status": "done", "count": 8}, "jobs": {"status": "running"}}


async def test_a_failing_progress_write_never_fails_the_research():
    async def report(progress):
        raise RuntimeError("database away")

    await _service(report)._step("site", "running")


async def test_progress_is_written_only_while_the_claim_is_held(pool, db_session):  # noqa: F811
    async with client() as c:
        run_id = uuid.UUID((await create(c, API, "progress-1")).json()["id"])
    claim = await research_run_db.claim_run(
        db_session, run_id=run_id, ttl=CLAIM_TTL, max_attempts=MAX_ATTEMPTS
    )

    await research_run_db.set_progress(
        db_session, claim=claim, progress={"site": {"status": "running"}}
    )
    stale = claim.__class__(**{**claim.__dict__, "attempt": claim.attempt + 1})
    await research_run_db.set_progress(
        db_session, claim=stale, progress={"site": {"status": "done"}}
    )

    run = await research_run_db.get_by_id(db_session, run_id=run_id)
    assert run.progress == {"site": {"status": "running"}}
