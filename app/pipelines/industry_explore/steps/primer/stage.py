"""Step 6: the primer, a short guide with numbered sources. Written again
only when it is a week old or the shared problems changed. A primer that
fails the checks keeps the last good one; with none, the page says the
primer is not ready yet and every other page still goes live."""

from __future__ import annotations

import logging
from datetime import timedelta

from app.core.logging import exception_fields
from app.domain.llm import LLMError
from app.pipelines.industry_explore.core.state import RefreshState
from app.pipelines.industry_explore.schemas.answers import PrimerAnswer
from app.pipelines.industry_explore.schemas.package import Primer
from app.pipelines.industry_explore.shared.model_calls import ModelStep
from app.pipelines.industry_explore.steps.primer.prompt import SYSTEM_PROMPT, source_line
from app.pipelines.industry_explore.steps.primer.rules import check, choose_sources

logger = logging.getLogger(__name__)
NOT_READY = Primer(status="not_ready")


class PrimerStage:
    name = "primer"
    required = False

    def __init__(self, model: ModelStep) -> None:
        self._model = model

    async def run(self, state: RefreshState) -> None:
        policy = state.policy
        old = state.previous.primer if state.previous else None
        shared = sorted(p.slug for p in state.problems if p.kind == "shared")
        fresh = (
            old is not None
            and old.status == "ready"
            and old.written_on is not None
            and state.run_date - old.written_on < timedelta(days=policy.primer_refresh_days)
            and old.problem_slugs == shared
        )
        fallback = old if old is not None and old.status == "ready" else NOT_READY
        state.primer = fallback
        if fresh or not state.companies:
            return
        if not self._model.available:
            state.notes.append("No model is set up, so the primer was not written again.")
            return
        sources = choose_sources(
            industry_name=state.industry.name,
            counts=state.counts,
            problems=state.problems,
            companies=state.companies,
            events=state.events,
            limit=policy.primer_max_sources,
        )
        if len(sources) < policy.primer_min_sources:
            state.notes.append("Too few sources to write a primer yet.")
            return
        data = "\n\n".join(source_line(s.n, s.title, s.text) for s in sources)
        try:
            answer = await self._model.ask(
                system_prompt=SYSTEM_PROMPT,
                source_data=f"Industry: {state.industry.name}\n\nSources:\n{data}",
                schema=PrimerAnswer,
            )
        except LLMError as exc:
            logger.warning(
                "industry_refresh.primer_call_failed",
                extra={"extra_fields": {"industry": state.industry.slug, **exception_fields(exc)}},
            )
            return
        sections, used = check(answer, sources)
        if len(used) < policy.primer_min_sources:
            state.notes.append("The new primer cited too few sources; the last good one stays.")
            return
        state.primer = Primer(
            status="ready",
            written_on=state.run_date,
            sections=sections,
            sources=[s.ref() for s in sources if s.n in used],
            problem_slugs=shared,
        )
