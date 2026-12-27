"""Stage 1: one model call turns the brief into a search plan (competitor
searches; per customer type, job keywords, place categories or web searches).
Later stages search only what the plan says. If the model is unavailable the
plan is built from the founder's own words, and the search goes on. A repeat
search for an unchanged product reuses the plan of the earlier one
(core/reuse.py), checked again by today's rules."""

from __future__ import annotations

import logging

from app.domain.llm import LLMError, StructuredLLMProvider
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.reuse import REUSED_FROM, REUSED_PLAN, Reuse
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.plan import SearchPlan
from app.pipelines.founder_customers.steps.plan import prompt as plan_prompt
from app.pipelines.founder_customers.steps.plan.rules import check_plan, fallback_plan, plan_notes

logger = logging.getLogger(__name__)

FALLBACK_NOTE = (
    "The search plan was built from your own words, because the planning model was unavailable."
)


class PlanStage:
    name = "plan"

    def __init__(
        self,
        llm: StructuredLLMProvider | None,
        policy: CustomerSearchPolicy,
        reuse: Reuse | None = None,
    ) -> None:
        self._llm = llm
        self._policy = policy
        self._reuse = reuse

    async def run(self, state: SearchState) -> None:
        earlier = await self._reuse.find(state.brief) if self._reuse is not None else None
        if earlier is not None:
            state.plan = check_plan(earlier.plan, state.brief, self._policy)
            state.usage[REUSED_PLAN] = True
            state.usage[REUSED_FROM] = earlier.search_id
            state.notes.extend(plan_notes(state.plan, state.brief))
            return
        plan = await self._model_plan(state)
        if plan is None:
            plan = fallback_plan(state.brief, self._policy)
            state.notes.append(FALLBACK_NOTE)
        state.plan = plan
        state.notes.extend(plan_notes(plan, state.brief))

    async def _model_plan(self, state: SearchState) -> SearchPlan | None:
        if self._llm is None:
            return None
        try:
            answer = await self._llm.generate_structured(
                system_prompt=plan_prompt.system_prompt(self._policy),
                source_data=plan_prompt.source_data(state.brief),
                schema=SearchPlan,
            )
        except LLMError as exc:
            logger.warning(
                "customer_search.plan_model_failed", extra={"extra_fields": {"code": exc.code}}
            )
            return None
        proposed = SearchPlan.model_validate(answer.value.model_dump())
        return check_plan(proposed, state.brief, self._policy)
