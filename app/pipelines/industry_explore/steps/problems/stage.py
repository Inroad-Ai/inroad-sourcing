"""Step 5: the problems inside an industry. Yesterday's places stay; only
new companies, or ones whose problem line changed, go to the model, with
the known problems listed so it joins them instead of inventing new names.
Every company gets exactly one place; code checks it."""

from __future__ import annotations

import logging

from app.core.logging import exception_fields
from app.domain.llm import LLMError
from app.pipelines.industry_explore.core.state import RefreshState
from app.pipelines.industry_explore.schemas.answers import ProblemsAnswer
from app.pipelines.industry_explore.schemas.package import Company
from app.pipelines.industry_explore.shared.model_calls import ModelStep, data_room
from app.pipelines.industry_explore.steps.problems.prompt import (
    SYSTEM_PROMPT,
    company_line,
    known_line,
)
from app.pipelines.industry_explore.steps.problems.rules import Registry, build

logger = logging.getLogger(__name__)


def _line(company: Company) -> str:
    return company.problem or company.one_line or company.quote


def _numbers(state: RefreshState) -> str:
    counts = state.counts
    if counts is None:
        return f"Companies: {len(state.companies)}. Other counts: not known yet."
    rounds = "not known" if counts.funding_rounds_12m is None else counts.funding_rounds_12m
    posts = "not known" if counts.hiring_posts_90d is None else counts.hiring_posts_90d
    return (
        f"Companies: {counts.companies}. Funding rounds in the last 12 months: {rounds}. "
        f"Hiring posts in the last 90 days: {posts}."
    )


class ProblemsStage:
    name = "problems"
    required = False

    def __init__(self, model: ModelStep) -> None:
        self._model = model

    async def run(self, state: RefreshState) -> None:
        previous = state.previous
        registry = Registry(previous.problems if previous else [])
        before = {c.domain: c.problem for c in previous.companies} if previous else {}
        todo = [
            c
            for c in state.companies
            if c.domain not in registry.places or before.get(c.domain) != c.problem
        ]
        for company in todo:
            registry.places.pop(company.domain, None)
        state.summary = previous.summary if previous else None
        state.usage["problems_todo"] = len(todo)

        if todo and not self._model.available:
            state.notes.append("No model is set up, so new companies wait under 'not known yet'.")
            registry.unknown(c.domain for c in todo)
        elif todo:
            await self._place(state, registry, todo)
        state.problems = build(
            registry, state.companies, shared_min=state.policy.shared_problem_min_companies
        )

    async def _place(self, state: RefreshState, registry: Registry, todo: list[Company]) -> None:
        policy = state.policy
        size = policy.problems_chunk_companies
        chunks = [todo[i : i + size] for i in range(0, len(todo), size)]
        for index, chunk in enumerate(chunks):
            last = index == len(chunks) - 1
            missing = await self._ask(state, registry, chunk, want_summary=last)
            if missing:  # asked once more, then "not known yet"
                again = [c for c in chunk if c.domain in set(missing)]
                left = await self._ask(state, registry, again, want_summary=False)
                registry.unknown(left)

    async def _ask(
        self, state: RefreshState, registry: Registry, chunk: list[Company], *, want_summary: bool
    ) -> list[str]:
        """Places the chunk; returns the domains still without a place."""
        numbered = {n: c.domain for n, c in enumerate(chunk, start=1)}
        known = "\n".join(known_line(*k) for k in registry.prompt_lines()) or "- none yet"
        rows = "\n".join(company_line(n, c.name, _line(c)) for n, c in enumerate(chunk, start=1))
        ask_summary = (
            f"Write the top-level summary. {_numbers(state)}"
            if want_summary
            else "Leave the top-level summary null."
        )
        source = (
            f"Industry: {state.industry.name}\n\nKnown problems:\n{known}\n\n"
            f"{ask_summary}\n\nCompanies:\n{rows}"
        )
        room = data_room(SYSTEM_PROMPT, ProblemsAnswer, max_input=self._model.max_input_bytes)
        if len(source.encode()) > room:
            half = len(chunk) // 2
            if half == 0:
                return list(numbered.values())
            first = await self._ask(state, registry, chunk[:half], want_summary=False)
            return first + await self._ask(state, registry, chunk[half:], want_summary=want_summary)
        try:
            answer = await self._model.ask(
                system_prompt=SYSTEM_PROMPT, source_data=source, schema=ProblemsAnswer
            )
        except LLMError as exc:
            logger.warning(
                "industry_refresh.problems_call_failed",
                extra={"extra_fields": {"industry": state.industry.slug, **exception_fields(exc)}},
            )
            return list(numbered.values())
        if want_summary and answer.summary:
            state.summary = answer.summary.strip()
        missing = registry.apply(answer, numbered)
        return [numbered[n] for n in missing]
