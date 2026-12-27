from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Protocol

from app.domain.llm import LLMCallBudget
from app.pipelines.people_search.core import progress
from app.pipelines.people_search.core.stage import Stage
from app.pipelines.people_search.core.state import SearchState
from app.pipelines.people_search.schemas.search import FoundPerson, PeopleSearchBrief

logger = logging.getLogger(__name__)

ProgressReport = Callable[[dict[str, Any]], Awaitable[None]]
PartialReport = Callable[[list[FoundPerson]], Awaitable[None]]

# Stages after which the people found so far are worth showing.
PARTIAL_AFTER = {"pages", "github"}
STOPPED_NOTE = "The search was stopped early."
OUT_OF_TIME_NOTE = "The search reached its time limit and kept what it had found."


class UsageMeter(Protocol):
    """Anything that spends on a provider. "olostep_credits" is summed."""

    def usage(self) -> dict[str, int]: ...


class PeopleSearchPipeline:
    def __init__(
        self,
        stages: Sequence[Stage],
        *,
        llm_budget: LLMCallBudget | None = None,
        meters: Sequence[UsageMeter] = (),
        plan_budget: LLMCallBudget | None = None,
    ) -> None:
        self._stages = list(stages)
        self._llm_budget = llm_budget
        self._plan_budget = plan_budget
        self._meters = list(meters)
        # The running search, kept so a cut-off run can still give what it found.
        self._state: SearchState | None = None

    async def run(
        self,
        brief: PeopleSearchBrief,
        on_progress: ProgressReport | None = None,
        on_partial: PartialReport | None = None,
        stop_requested: Callable[[], Awaitable[bool]] | None = None,
        deadline_seconds: float | None = None,
    ) -> SearchState:
        """Past `deadline_seconds` the running stage is cut off, and the people
        found so far still go through the checks."""
        ends_at = None
        if deadline_seconds is not None:
            ends_at = asyncio.get_running_loop().time() + deadline_seconds
        state = SearchState(brief=brief, plan=brief.plan, stop_requested=stop_requested)
        self._state = state

        async def report(event: dict[str, Any]) -> None:
            if on_progress is None:
                return
            try:
                await on_progress(event)
            except Exception:  # noqa: BLE001 - progress never fails a search
                logger.warning("people_search.progress_failed")

        async def share_partial() -> None:
            gates = next((s for s in self._stages if s.name == "gates"), None)
            preview = getattr(gates, "preview", None)
            if on_partial is None or preview is None or not state.people:
                return
            try:
                await on_partial(await preview(state))
            except Exception:  # noqa: BLE001 - a preview never fails a search
                logger.warning("people_search.partial_failed")

        state.share = share_partial
        try:
            for stage in self._stages:
                # Work that need not wait for the stages before it.
                begin = getattr(stage, "begin", None)
                if begin is not None:
                    await begin(state)
            await self._run_stages(state, report, share_partial, ends_at)
        finally:
            for stage in self._stages:
                close = getattr(stage, "close", None)
                if close is not None:
                    await close()
        if state.cancelled:
            state.notes.append(STOPPED_NOTE)
        if state.out_of_time:
            state.notes.append(OUT_OF_TIME_NOTE)
        self._count_usage(state)
        return state

    async def _run_stages(
        self,
        state: SearchState,
        report: ProgressReport,
        share_partial: Callable[[], Awaitable[None]],
        ends_at: float | None,
    ) -> None:
        for stage in self._stages:
            if state.stopped:
                break
            # A stopped search still checks what it found, which costs nothing.
            checks = stage.name == "gates"
            if not checks and (state.out_of_time or await state.should_stop()):
                continue
            label = progress.LABELS.get(stage.name, stage.name)
            running = {"stage": stage.name, "state": "started", "label": label}
            await report(running)

            async def tell(running: dict[str, Any] = running) -> None:
                await report({**running, "counts": progress.counts(state)})

            state.tell = tell
            started = time.perf_counter()
            limit = asyncio.timeout_at(None if checks else ends_at)
            try:
                async with limit:
                    await stage.run(state)
            except TimeoutError:
                if not limit.expired():
                    raise
                state.out_of_time = True
            state.timings.append(
                {"stage": stage.name, "ms": round((time.perf_counter() - started) * 1000)}
            )
            await report(
                {
                    "stage": stage.name,
                    "state": "done",
                    "label": label,
                    "detail": progress.summary(stage.name, state),
                    "counts": progress.counts(state),
                }
            )
            if stage.name in PARTIAL_AFTER:
                await share_partial()

    async def salvage(self, note: str) -> SearchState | None:
        """After a run that was cut off: the people it had found, through the
        same checks as any answer, with `note`. No search, read or model call.
        None when there is nobody to show."""
        state = self._state
        gates = next((s for s in self._stages if s.name == "gates"), None)
        if state is None or gates is None or not state.people:
            return None
        await gates.run(state)
        if not state.people:
            return None
        state.notes.append(note)
        self._count_usage(state)
        return state

    def _count_usage(self, state: SearchState) -> None:
        state.usage.update(_usage(self._llm_budget, self._meters))
        if self._plan_budget is not None:
            state.usage["llm_calls"] += self._plan_budget.calls


def _usage(budget: LLMCallBudget | None, meters: Sequence[UsageMeter]) -> dict[str, int]:
    merged: dict[str, int] = {}
    for meter in meters:
        for key, value in meter.usage().items():
            merged[key] = merged.get(key, 0) + value
    return {
        "olostep_credits": merged.get("olostep_credits", 0),
        "olostep_searches": merged.get("olostep_searches", 0),
        "olostep_reads": merged.get("olostep_page_reads", 0),
        "llm_calls": budget.calls if budget is not None else 0,
        # inroad-api reads team pages and counts the empty ones itself.
        "team_pages_empty": 0,
        "web_search_cache_hits": merged.get("web_search_cache_hits", 0),
        "page_read_cache_hits": merged.get("page_read_cache_hits", 0),
        # Free: GitHub's API costs no credits.
        "github_searches": merged.get("github_searches", 0),
        "github_profiles": merged.get("github_profiles", 0),
        "github_repo_reads": merged.get("github_repo_reads", 0),
    }


def result_to_dict(state: SearchState) -> dict[str, Any]:
    """The stored result: what GET /v1/people-searches/{id} reads back."""
    return {
        "companies": [c.model_dump(mode="json") for c in state.companies],
        "people": [p.model_dump(mode="json") for p in state.people],
        "removed": dict(state.removed),
        "notes": state.notes,
        "usage": state.usage,
        "needs_detail": state.needs_detail,
        "timings": state.timings,
    }


def plan_to_dict(state: SearchState) -> dict[str, Any] | None:
    return state.plan.model_dump(mode="json") if state.plan is not None else None
