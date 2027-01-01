from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Protocol

from app.domain.llm import LLMCallBudget
from app.pipelines.founder_customers.core import early, progress
from app.pipelines.founder_customers.core.policy import (
    DEFAULT_CUSTOMER_SEARCH_POLICY,
    CustomerSearchPolicy,
)
from app.pipelines.founder_customers.core.stage import Stage
from app.pipelines.founder_customers.core.state import MarketPreview, Preview, SearchState
from app.pipelines.founder_customers.schemas.customer_search import (
    CustomerSearchBrief,
    FoundCompetitor,
    FoundCustomer,
    FoundInvestor,
)
from app.pipelines.founder_customers.steps.contacts.stage import with_routes

logger = logging.getLogger(__name__)

# Called with one event as a stage starts and as it ends (core/progress.py).
ProgressReport = Callable[[dict[str, Any]], Awaitable[None]]
# Called with the customers checked so far, while the search still runs.
CustomersReport = Callable[[list[FoundCustomer]], Awaitable[None]]
# Called with the competitors and investors, each time one of the lists grows.
MarketReport = Callable[[list[FoundCompetitor], list[FoundInvestor]], Awaitable[None]]

NO_STAGES_NOTE = "No search stages are enabled yet, so both lists are empty."


class UsageMeter(Protocol):
    """Anything that spends on a provider and reports it. An
    "olostep_credits" entry is summed across meters."""

    def usage(self) -> dict[str, int]: ...


class CustomerSearchPipeline:
    def __init__(
        self,
        stages: Sequence[Stage],
        *,
        llm_budget: LLMCallBudget | None = None,
        meters: Sequence[UsageMeter] = (),
        policy: CustomerSearchPolicy = DEFAULT_CUSTOMER_SEARCH_POLICY,
        short: Mapping[str, Sequence[Stage]] | None = None,
    ) -> None:
        """`short` holds the stages of a search for one thing only, by the
        brief's task; any other task runs `stages`."""
        self._short = dict(short or {})
        self._early_list_size = policy.early_list_size
        self._stages = list(stages)
        self._llm_budget = llm_budget
        self._meters = list(meters)

    async def run(
        self,
        brief: CustomerSearchBrief,
        on_progress: ProgressReport | None = None,
        on_customers: CustomersReport | None = None,
        on_market: MarketReport | None = None,
    ) -> SearchState:
        state = SearchState(brief=brief)
        first_live: list[float] = []
        if on_customers is not None:
            state.preview = _preview(state, on_customers, time.perf_counter(), first_live)
            state.early.size = self._early_list_size
        if on_market is not None:
            state.market_preview = _market_preview(state, on_market)
        stages = list(self._short.get(brief.task, self._stages))
        if not stages:
            state.notes.append(NO_STAGES_NOTE)

        async def report(event: dict[str, Any]) -> None:
            if on_progress is None:
                return
            try:
                await on_progress(event)
            except Exception:  # noqa: BLE001 - reporting progress never fails a search
                logger.warning("customer_search.progress_failed")

        i = 0
        while i < len(stages):
            if getattr(stages[i], "finds_competitors", False) and i + 1 < len(stages):
                await self._alongside(stages[i], stages[i + 1], state, report)
                i += 2
            else:
                await self._stage(stages[i], state, report)
                i += 1
        if first_live:
            state.timings.append(
                {
                    "stage": "first_live",
                    "ms": round(first_live[0] * 1000),
                    "first_live_seconds": round(first_live[0], 1),
                }
            )
        if self._llm_budget is not None:
            state.usage.update(
                llm_calls=self._llm_budget.calls,
                llm_input_tokens=self._llm_budget.input_tokens,
                llm_output_tokens=self._llm_budget.output_tokens,
            )
        credits = 0
        for meter in self._meters:
            usage = dict(meter.usage())
            credits += usage.pop("olostep_credits", 0)
            state.usage.update(usage)
        if self._meters:
            # What Olostep bills for the whole search, every source together.
            state.usage["olostep_credits"] = credits
        return state

    async def _stage(
        self,
        stage: Stage,
        state: SearchState,
        report: ProgressReport,
        timing_at: int | None = None,
    ) -> None:
        label = progress.LABELS.get(stage.name, stage.name)
        await report({"stage": stage.name, "state": "started", "label": label})
        started = time.perf_counter()
        await stage.run(state)
        await state.market_preview()
        timing = {"stage": stage.name, "ms": round((time.perf_counter() - started) * 1000)}
        state.timings.insert(len(state.timings) if timing_at is None else timing_at, timing)
        await report(
            {
                "stage": stage.name,
                "state": "done",
                "label": label,
                "detail": progress.summary(stage.name, state),
            }
        )

    async def _alongside(
        self, finder: Stage, then: Stage, state: SearchState, report: ProgressReport
    ) -> None:
        """Runs the stage after the competitor stage at the same time as it.
        That stage starts at once and waits for the competitors only where it
        reads them, and for the competitor searches before its own web
        searches. The competitor stage's timing and note keep their place first."""
        state.competitors_known.clear()
        state.competitors_searched.clear()
        timing_at = len(state.timings)
        state.competitor_notes_at = len(state.notes)

        async def find() -> None:
            try:
                await self._stage(finder, state, report, timing_at)
            finally:
                state.competitors_searched.set()
                state.competitors_known.set()
            await early.refresh(state)

        tasks = [asyncio.create_task(find()), asyncio.create_task(self._stage(then, state, report))]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise


def _preview(
    state: SearchState, on_customers: CustomersReport, started: float, first_live: list[float]
) -> Preview:
    """Notes in `first_live` how long the first shown customer took."""

    async def show(customers: list[FoundCustomer]) -> None:
        try:
            await on_customers(with_routes(customers, state.pages))
            if customers and not first_live:
                first_live.append(time.perf_counter() - started)
        except Exception:  # noqa: BLE001 - showing early customers never fails a search
            logger.warning("customer_search.preview_failed")

    return show


def _market_preview(state: SearchState, on_market: MarketReport) -> MarketPreview:
    shown = (0, 0)

    async def show() -> None:
        nonlocal shown
        found = (len(state.competitors), len(state.investors))
        if found == shown:
            return
        shown = found
        try:
            await on_market(list(state.competitors), list(state.investors))
        except Exception:  # noqa: BLE001 - a view; the search goes on without it
            logger.warning("customer_search.market_preview_failed")

    return show


def result_to_dict(state: SearchState) -> dict[str, Any]:
    """The stored result: what GET /v1/customer-searches/{id} reads back."""
    return {
        "competitors": [competitor.model_dump(mode="json") for competitor in state.competitors],
        "investors": [investor.model_dump(mode="json") for investor in state.investors],
        "customers": [customer.model_dump(mode="json") for customer in state.customers],
        "candidates_seen": state.candidates_seen,
        "removed": dict(state.removed),
        "notes": state.notes,
        "usage": state.usage,
        "timings": state.timings,
    }


def plan_to_dict(state: SearchState) -> dict[str, Any] | None:
    return state.plan.model_dump(mode="json") if state.plan is not None else None
