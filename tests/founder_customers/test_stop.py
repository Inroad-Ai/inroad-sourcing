"""A caller stopping a search: nothing more is paid for, and the search ends
as stopped, whether it was still queued or already running."""

from __future__ import annotations

import asyncio

from app.core.settings import settings
from app.pipelines.founder_customers.api import service as customer_search_api
from app.pipelines.founder_customers.core import cancel
from app.pipelines.founder_customers.core.runner import CustomerSearchPipeline
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.jobs import find_customers as job
from tests.founder_customers.test_search import BRIEF, _pending, sessions  # noqa: F401
from tests.test_research_ownership import API, INTEL, as_, client, code, pool  # noqa: F401


class Flags:
    """The two Redis calls a stop needs, in memory."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.values[key] = value

    async def get(self, key: str) -> str | None:
        return self.values.get(key)


class AsksToStop:
    """A stage during which the caller asks to stop, and which never ends."""

    name = "slow"

    def __init__(self, redis: Flags, search_id: str) -> None:
        self.redis, self.search_id = redis, search_id
        self.cancelled = False

    async def run(self, state: SearchState) -> None:
        await cancel.request(self.redis, self.search_id)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class Closed:
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


async def test_a_running_search_is_cancelled_and_ends_as_stopped(sessions, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "customer_search_enabled", True)
    monkeypatch.setattr(job, "STOP_POLL_SECONDS", 0.01)
    search = await _pending(sessions)
    redis, closable = Flags(), Closed()
    stage = AsksToStop(redis, str(search.id))
    monkeypatch.setattr(
        job,
        "_pipeline",
        lambda redis=None, search_id="": (CustomerSearchPipeline([stage]), [closable]),
    )

    async def nothing(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(job.progress, "append", nothing)

    await asyncio.wait_for(job.find_customers({"redis": redis}, str(search.id)), timeout=10)

    await sessions.refresh(search)
    assert (search.status, search.error_code) == ("failed", "stopped")
    assert stage.cancelled and closable.closed


async def test_a_search_stopped_while_queued_never_starts(sessions, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "customer_search_enabled", True)
    started: list[str] = []
    monkeypatch.setattr(
        job, "_pipeline", lambda redis=None, search_id="": started.append(search_id)
    )
    search = await _pending(sessions)
    redis = Flags()
    await cancel.request(redis, str(search.id))

    await job.find_customers({"redis": redis}, str(search.id))

    await sessions.refresh(search)
    assert (search.status, search.error_code) == ("failed", "stopped")
    assert started == []


async def test_only_the_caller_who_started_a_search_can_stop_it(pool, db_session, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "customer_search_enabled", True)
    redis = Flags()
    redis.enqueue_job = pool.enqueue_job  # type: ignore[attr-defined]
    monkeypatch.setattr(customer_search_api, "get_redis_pool", lambda: redis)
    async with client() as c:
        created = await c.post(
            "/v1/customer-searches", json={"request_id": "stop-1", **BRIEF}, headers=as_(API)
        )
        url = f"/v1/customer-searches/{created.json()['id']}/cancel"
        theirs = await c.post(url, headers=as_(INTEL))
        assert redis.values == {}
        mine = await c.post(url, headers=as_(API))

    assert (theirs.status_code, code(theirs)) == (404, "customer_search_not_found")
    assert mine.status_code == 202
    assert await cancel.requested(redis, created.json()["id"])
