"""Stage 1 (AI 1): one model call turns "who" into a search plan. Skipped
when the request brings the plan (a wider round). Without the model the plan
is built from the user's own words."""

from __future__ import annotations

import logging

from app.domain.llm import (
    LLMAuthenticationError,
    LLMBudgetExceededError,
    LLMError,
    LLMInputTooLargeError,
    StructuredLLMProvider,
)
from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.state import SearchState
from app.pipelines.people_search.schemas.plan import SearchPlan
from app.pipelines.people_search.shared.founder_helpers import ask
from app.pipelines.people_search.steps.plan import prompt as plan_prompt
from app.pipelines.people_search.steps.plan.rules import (
    check_plan,
    fallback_plan,
    round_place,
    round_roles,
)

logger = logging.getLogger(__name__)

FALLBACK_NOTE = "The search was planned from your own words, because the model was unavailable."
VAGUE_NOTE = "Say a little more about who you want to meet, so the search knows where to look."
# Trying again would get the same answer, or cannot be sent.
_FINAL = (LLMBudgetExceededError, LLMAuthenticationError, LLMInputTooLargeError)


class PlanStage:
    name = "plan"

    def __init__(self, llm: StructuredLLMProvider | None, policy: PeopleSearchPolicy) -> None:
        self._llm = llm
        self._policy = policy

    async def run(self, state: SearchState) -> None:
        brief = state.brief
        if brief.plan is not None:
            plan = check_plan(brief.plan, brief, self._policy)
        else:
            planned = await self._model_plan(state)
            if planned is None:
                planned = fallback_plan(brief, self._policy)
                state.notes.append(FALLBACK_NOTE)
            plan = planned
        state.plan = plan
        if plan.too_vague:
            state.needs_detail = True
            state.notes.append(VAGUE_NOTE)
            return
        state.place = round_place(plan, brief.round)
        state.roles = round_roles(plan, brief.round)

    async def _model_plan(self, state: SearchState) -> SearchPlan | None:
        """Up to plan_llm_attempts tries, on the plan's own budget (the job
        gives it one), so a flaky answer does not leave a weak plan."""
        if self._llm is None:
            return None
        for _ in range(self._policy.plan_llm_attempts):
            try:
                answer = await ask(
                    self._llm,
                    system_prompt=plan_prompt.system_prompt(self._policy),
                    source_data=plan_prompt.source_data(state.brief),
                    schema=SearchPlan,
                    rate_limit_wait=self._policy.rate_limit_wait_seconds,
                )
            except _FINAL as exc:
                logger.warning(
                    "people_search.plan_model_failed", extra={"extra_fields": {"code": exc.code}}
                )
                return None
            except LLMError as exc:
                logger.warning(
                    "people_search.plan_model_retry", extra={"extra_fields": {"code": exc.code}}
                )
                continue
            return check_plan(answer, state.brief, self._policy)
        return None
