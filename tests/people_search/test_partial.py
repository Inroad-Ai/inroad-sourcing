"""People shown while a search runs: shared after the stages that find them,
kept in Redis, and read back only until the search finishes."""

from __future__ import annotations

import asyncio

import pytest

from app.pipelines.people_search.core import partial
from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.runner import OUT_OF_TIME_NOTE, PeopleSearchPipeline
from app.pipelines.people_search.core.state import SearchState
from app.pipelines.people_search.schemas.plan import SearchPlan
from app.pipelines.people_search.steps.gates.stage import GatesStage
from tests.people_search.fakes import brief
from tests.people_search.test_gates import person

pytestmark = pytest.mark.asyncio


class Stage:
    def __init__(self, name, people=()):
        self.name = name
        self._people = list(people)

    async def run(self, state: SearchState) -> None:
        state.people += self._people


class Roles:
    name = "plan"

    async def run(self, state: SearchState) -> None:
        state.roles = ["Product Manager"]
        state.plan = SearchPlan()


class Redis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def set(self, key, value, ex=None):
        self.data[key] = value

    async def get(self, key):
        return self.data.get(key)


async def test_people_are_shared_after_pages_and_checked_like_the_final_list():
    seen: list[list[str]] = []

    async def on_partial(people):
        seen.append([p.name for p in people])

    stages = [
        Roles(),
        Stage("pages", [person(), person(name="Hira Noor", title="Cook")]),
        Stage("github", [person(name="Bilal Ahmed", org="Abhi")]),
        GatesStage(PeopleSearchPolicy()),
    ]
    pipeline = PeopleSearchPipeline(stages)
    state = await pipeline.run(brief(), on_partial=on_partial)
    assert seen == [["Ayesha Khan"], ["Ayesha Khan", "Bilal Ahmed"]]
    assert [p.name for p in state.people] == ["Ayesha Khan", "Bilal Ahmed"]


async def test_a_failing_preview_does_not_fail_the_search():
    async def on_partial(people):
        raise ConnectionError("redis is down")

    pipeline = PeopleSearchPipeline(
        [Roles(), Stage("pages", [person()]), GatesStage(PeopleSearchPolicy())]
    )
    state = await pipeline.run(brief(), on_partial=on_partial)
    assert [p.name for p in state.people] == ["Ayesha Khan"]


async def test_partial_people_round_trip_through_redis():
    redis = Redis()
    assert await partial.read(redis, "s1") == []
    await partial.write(redis, "s1", [person()])
    assert [p.name for p in await partial.read(redis, "s1")] == ["Ayesha Khan"]


class Slow:
    """Finds someone, then never ends on its own."""

    name = "pages"

    async def run(self, state: SearchState) -> None:
        state.people.append(person())
        await asyncio.sleep(60)


async def test_people_found_before_the_time_limit_are_checked_and_kept():
    later = Stage("github", [person(name="Bilal Ahmed", org="Abhi")])
    stages = [Roles(), Slow(), later, GatesStage(PeopleSearchPolicy())]
    state = await PeopleSearchPipeline(stages).run(brief(), deadline_seconds=0.05)
    assert [p.name for p in state.people] == ["Ayesha Khan"]
    assert state.out_of_time and OUT_OF_TIME_NOTE in state.notes


async def test_a_timeout_inside_a_stage_is_not_the_time_limit():
    class Broken:
        name = "pages"

        async def run(self, state: SearchState) -> None:
            raise TimeoutError

    with pytest.raises(TimeoutError):
        await PeopleSearchPipeline([Roles(), Broken()]).run(brief(), deadline_seconds=60)
