"""The seed of an asked-for industry always reaches a worker that knows it,
and a failed seed never leaves its industry waiting."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from app.jobs.worker import WorkerSettings
from app.pipelines.industry_explore.jobs import seed_industry as seed_job


def _names(functions: Any) -> set[str]:
    return {getattr(f, "name", None) or f.__name__ for f in functions}


def test_the_local_worker_runs_every_explore_job():
    from scripts.run_dev_worker import build_worker

    local = build_worker(mock_olostep=True)
    explore = {n for n in _names(WorkerSettings.functions) if "industry" in n}
    assert explore == {"seed_industry", "refresh_industry"}
    assert explore <= set(local.functions)
    local_crons = {c.name for c in local.cron_jobs}
    production_crons = {c.name for c in WorkerSettings.cron_jobs if "industr" in c.name}
    assert production_crons and production_crons <= local_crons


class Redis:
    default_queue_name = "arq:test"

    def __init__(self) -> None:
        self.enqueued: list[str] = []

    async def enqueue_job(self, name: str, *args: Any, _job_id: str) -> Any:
        if _job_id == f"seed_industry:{args[0]}":
            return None  # the usual id is taken
        self.enqueued.append(_job_id)
        return object()


def _patch(monkeypatch, *, seeded: set[str], failed: bool) -> list[str]:
    started: list[str] = []

    @asynccontextmanager
    async def sessions():
        yield None

    async def seeded_sources(db, *, slug, sources):
        return seeded

    async def failed_before(redis, slug):
        return failed

    async def start_one(redis, slug):
        started.append(slug)

    monkeypatch.setattr(seed_job, "_sessions", sessions)
    monkeypatch.setattr(seed_job.companies_db, "seeded_sources", seeded_sources)
    monkeypatch.setattr(seed_job, "_failed_before", failed_before)
    monkeypatch.setattr(seed_job, "start_one", start_one)
    return started


async def test_a_failed_seed_is_queued_again_under_a_new_id(monkeypatch):
    started = _patch(monkeypatch, seeded=set(), failed=True)
    redis = Redis()
    await seed_job.start_seed(redis, "ai-video")
    assert len(redis.enqueued) == 1
    assert redis.enqueued[0].startswith("seed_industry:ai-video:")
    assert started == []


async def test_a_seed_still_queued_is_left_alone(monkeypatch):
    started = _patch(monkeypatch, seeded=set(), failed=False)
    redis = Redis()
    await seed_job.start_seed(redis, "ai-video")
    assert redis.enqueued == [] and started == []


async def test_a_seeded_industry_goes_straight_to_its_build(monkeypatch):
    started = _patch(monkeypatch, seeded={"olostep_industry"}, failed=True)
    redis = Redis()
    await seed_job.start_seed(redis, "ai-video")
    assert redis.enqueued == [] and started == ["ai-video"]


async def test_an_unreadable_earlier_result_counts_as_not_failed():
    class Broken:
        default_queue_name = "arq:test"

        async def get(self, *a: Any, **k: Any) -> Any:
            raise ConnectionError("down")

    assert await seed_job._failed_before(Broken(), "ai-video") is False
