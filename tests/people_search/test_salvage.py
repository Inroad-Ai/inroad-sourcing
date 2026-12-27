"""The time limit or a broken step after people were found: they are returned,
checked like any answer, with a plain note. With nobody found, it still fails."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from app.pipelines.people_search.jobs import find_people as job
from app.pipelines.people_search.steps.gates.stage import GatesStage
from tests.people_search.fakes import OlostepFake
from tests.people_search.test_job import _pending, sessions, use  # noqa: F401

pytestmark = pytest.mark.asyncio


def _break_after_the_pages(monkeypatch, how: str) -> None:
    """GitHub runs right after the pages: it hangs past the limit or blows up."""

    async def run(self, state):
        if how == "deadline":
            await asyncio.sleep(3600)
        raise RuntimeError("broken step")

    monkeypatch.setattr(job.GithubStage, "run", run)
    if how == "deadline":
        short = replace(job.DEFAULT_PEOPLE_SEARCH_POLICY, deadline_seconds=3.0)
        monkeypatch.setattr(job, "DEFAULT_PEOPLE_SEARCH_POLICY", short)


@pytest.mark.parametrize(
    "how,note", [("deadline", job.OUT_OF_TIME_NOTE), ("error", job.STEP_FAILED_NOTE)]
)
async def test_people_already_found_are_returned(sessions, monkeypatch, how, note):  # noqa: F811
    use(monkeypatch, OlostepFake(), {"find_pages": True})
    _break_after_the_pages(monkeypatch, how)
    search = await _pending(sessions)

    await job.find_people({}, str(search.id))

    await sessions.refresh(search)
    assert (search.status, search.error_code) == ("completed", None)
    assert [p["name"] for p in search.result["people"]] == ["Ayesha Khan", "Bilal Ahmed"]
    assert note in search.result["notes"]
    # The plan, the first page alone, then the other page.
    assert search.result["usage"]["llm_calls"] == 3


async def test_with_nobody_found_the_time_limit_still_fails_the_search(
    sessions,  # noqa: F811
    monkeypatch,
):
    use(monkeypatch, OlostepFake(search=lambda query: []))
    _break_after_the_pages(monkeypatch, "deadline")
    search = await _pending(sessions)

    await job.find_people({}, str(search.id))

    await sessions.refresh(search)
    assert (search.status, search.error_code) == ("failed", "deadline_exceeded")


async def test_a_run_still_going_past_the_backstop_is_salvaged(sessions, monkeypatch):  # noqa: F811
    use(monkeypatch, OlostepFake(), {"find_pages": True})
    short = replace(job.DEFAULT_PEOPLE_SEARCH_POLICY, deadline_seconds=3.0)
    monkeypatch.setattr(job, "DEFAULT_PEOPLE_SEARCH_POLICY", short)
    monkeypatch.setattr(job, "BACKSTOP_SECONDS", 0.1)
    checks = GatesStage.run
    calls = 0

    async def hang_once(self, state):
        nonlocal calls
        calls += 1
        if calls == 1:
            # The last step has no time limit of its own.
            await asyncio.Event().wait()
        await checks(self, state)

    monkeypatch.setattr(GatesStage, "run", hang_once)
    search = await _pending(sessions)

    await job.find_people({}, str(search.id))

    await sessions.refresh(search)
    assert (search.status, search.error_code, calls) == ("completed", None, 2)
    assert [p["name"] for p in search.result["people"]] == ["Ayesha Khan", "Bilal Ahmed"]
    assert search.result["notes"].count(job.OUT_OF_TIME_NOTE) == 1
