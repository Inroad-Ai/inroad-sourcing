from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any, Protocol

from app.domain.llm import LLMCallBudget
from app.pipelines.founder_customers.core.stage import Stage
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.customer_search import CustomerSearchBrief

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
    ) -> None:
        self._stages = list(stages)
        self._llm_budget = llm_budget
        self._meters = list(meters)

    async def run(self, brief: CustomerSearchBrief) -> SearchState:
        state = SearchState(brief=brief)
        if not self._stages:
            state.notes.append(NO_STAGES_NOTE)
        for stage in self._stages:
            started = time.perf_counter()
            await stage.run(state)
            state.timings.append(
                {"stage": stage.name, "ms": round((time.perf_counter() - started) * 1000)}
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


def result_to_dict(state: SearchState) -> dict[str, Any]:
    """The stored result: what GET /v1/customer-searches/{id} reads back."""
    return {
        "competitors": [competitor.model_dump(mode="json") for competitor in state.competitors],
        "customers": [customer.model_dump(mode="json") for customer in state.customers],
        "candidates_seen": state.candidates_seen,
        "removed": dict(state.removed),
        "notes": state.notes,
        "usage": state.usage,
        "timings": state.timings,
    }


def plan_to_dict(state: SearchState) -> dict[str, Any] | None:
    return state.plan.model_dump(mode="json") if state.plan is not None else None
