"""A customer search reports what it is doing as it goes: each stage when it
starts and what it found when it ends, so the founder watches the search
instead of a timer. Public names and counts only; reporting never fails a
search."""

from __future__ import annotations

from typing import Any

from app.pipelines.founder_customers.core import progress
from app.pipelines.founder_customers.core.runner import CustomerSearchPipeline
from tests.founder_customers.test_search import (  # noqa: F401
    AddsCompetitor,
    SeesCompetitors,
    brief,
    sessions,
)
from tests.test_research_ownership import pool  # noqa: F401


class _Redis:
    def __init__(self) -> None:
        self.lists: dict[str, list[str]] = {}

    async def rpush(self, key: str, value: str) -> None:
        self.lists.setdefault(key, []).append(value)

    async def expire(self, key: str, seconds: int) -> None:
        return None

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        return self.lists.get(key, [])


async def test_each_stage_says_when_it_starts_and_what_it_found():
    events: list[dict[str, Any]] = []

    async def report(event: dict[str, Any]) -> None:
        events.append(event)

    await CustomerSearchPipeline([AddsCompetitor(), SeesCompetitors()]).run(
        brief(), on_progress=report
    )

    assert [(e["stage"], e["state"]) for e in events] == [
        ("competitors", "started"),
        ("competitors", "done"),
        ("customers", "started"),
        ("customers", "done"),
    ]
    assert events[0]["label"] == "Looking for products like yours"
    assert events[1]["detail"] == "1 competitor found: KodeKloud"
    assert "Acme" in events[3]["detail"]


async def test_a_broken_progress_store_never_fails_the_search():
    async def broken(event: dict[str, Any]) -> None:
        raise ConnectionError("redis down")

    state = await CustomerSearchPipeline([AddsCompetitor()]).run(brief(), on_progress=broken)
    assert [c.name for c in state.competitors] == ["KodeKloud"]


async def test_progress_is_kept_per_search_and_read_back_in_order():
    redis = _Redis()
    await progress.append(redis, "s-1", {"stage": "plan", "state": "started"})
    await progress.append(redis, "s-1", {"stage": "plan", "state": "done"})
    await progress.append(redis, "s-2", {"stage": "plan", "state": "started"})

    events = await progress.read(redis, "s-1")

    assert [(e["stage"], e["state"]) for e in events] == [("plan", "started"), ("plan", "done")]
    assert all("at" in e for e in events)


async def test_the_job_records_progress_and_the_status_read_returns_it(
    sessions,  # noqa: F811
    pool,  # noqa: F811
    monkeypatch,
):
    from app.core.settings import settings
    from app.pipelines.founder_customers.api import service as customer_search_api
    from app.pipelines.founder_customers.jobs import find_customers as job
    from tests.founder_customers.test_search import BRIEF, _pending
    from tests.test_research_ownership import API, as_, client

    redis = _Redis()
    monkeypatch.setattr(settings, "customer_search_enabled", True)
    monkeypatch.setattr(
        job,
        "_pipeline",
        lambda redis=None, search_id="": (CustomerSearchPipeline([AddsCompetitor()]), []),
    )
    monkeypatch.setattr(customer_search_api, "get_redis_pool", lambda: redis)
    assert BRIEF
    search = await _pending(sessions)

    await job.find_customers({"redis": redis}, str(search.id))
    async with client() as c:
        read = await c.get(f"/v1/customer-searches/{search.id}", headers=as_(API))

    events = read.json()["progress"]
    assert [(e["stage"], e["state"]) for e in events] == [
        ("competitors", "started"),
        ("competitors", "done"),
    ]
    assert events[1]["detail"] == "1 competitor found: KodeKloud"
