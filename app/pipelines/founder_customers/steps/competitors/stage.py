"""Stage 2: competitors, by name only. Runs the plan's competitor searches,
keeps one result per product website, and one model call picks the results
that sell the same kind of product. No competitor page is read. A repeat
search for an unchanged product reads the competitors back from the earlier
search instead (core/reuse.py)."""

from __future__ import annotations

import asyncio
import logging

from app.domain.llm import LLMError, StructuredLLMProvider
from app.domain.olostep import SearchHit
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.reuse import (
    REUSED_COMPETITORS,
    REUSED_FROM,
    Reuse,
)
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.competitors import CompetitorPicks
from app.pipelines.founder_customers.schemas.customer_search import CustomerSearchBrief
from app.pipelines.founder_customers.shared.web_search import WebSearch
from app.pipelines.founder_customers.steps.competitors import prompt as competitor_prompt
from app.pipelines.founder_customers.steps.competitors.results import rank_sites, site_domain
from app.pipelines.founder_customers.steps.competitors.rules import competitors_from_picks

logger = logging.getLogger(__name__)

NO_WEB_SEARCH_NOTE = "Competitors were not searched, because web search is not set up."
SEARCH_DOWN_NOTE = "Competitors were not searched, because web search did not answer this time."
NO_RESULTS_NOTE = "The web searches found no product websites, so no competitors are listed."
MODEL_FAILED_NOTE = "Competitors could not be picked, because the model was unavailable."
NONE_FOUND_NOTE = "No competitor was found in the web search results."
NO_MORE_NOTE = "This search found no competitor you do not already have."


class CompetitorStage:
    name = "competitors"
    # The stage after this one starts at the same time (core/runner.py).
    finds_competitors = True

    def __init__(
        self,
        search: WebSearch | None,
        llm: StructuredLLMProvider | None,
        policy: CustomerSearchPolicy,
        reuse: Reuse | None = None,
    ) -> None:
        self._search = search
        self._llm = llm
        self._policy = policy
        self._reuse = reuse

    async def run(self, state: SearchState) -> None:
        # Stages alongside may add notes meanwhile; this one's stays before theirs.
        at = state.competitor_notes_at
        if at is None:
            at = len(state.notes)
        try:
            hit_lists = await self._searches(state, at)
        finally:
            # The web searches alongside may go now: these had their turns first.
            state.competitors_searched.set()
        if hit_lists is None or self._search is None:
            return
        website = state.brief.product.website
        sites = rank_sites(
            hit_lists,
            own_domain=site_domain(website) if website else None,
            limit=self._policy.max_competitor_sites,
            known=self._known_sites(state.brief),
        )
        asked_for_more = state.brief.task == "competitors"
        if not sites:
            nothing = NO_MORE_NOTE if asked_for_more else NO_RESULTS_NOTE
            state.notes.insert(at, SEARCH_DOWN_NOTE if self._search.is_down else nothing)
            return
        picks = await self._picks(state, sites)
        if picks is None:
            state.notes.insert(at, MODEL_FAILED_NOTE)
            return
        state.competitors = competitors_from_picks(
            picks.competitors, sites, own_name=state.brief.product.name, policy=self._policy
        )
        if asked_for_more:
            names = {known.name.casefold() for known in state.brief.known_competitors}
            state.competitors = [c for c in state.competitors if c.name.casefold() not in names]
        if not state.competitors:
            state.notes.insert(at, NO_MORE_NOTE if asked_for_more else NONE_FOUND_NOTE)

    @staticmethod
    def _known_sites(brief: CustomerSearchBrief) -> set[str]:
        """Left out only when the founder asked for more: a full search lists
        the competitors it finds, known or not."""
        if brief.task != "competitors":
            return set()
        sites = (site_domain(known.website) for known in brief.known_competitors)
        return {site for site in sites if site}

    async def _searches(self, state: SearchState, at: int) -> list[list[SearchHit]] | None:
        """The plan's competitor searches, or None when the competitors were
        reused or web search is not set up."""
        # Asking for more means looking again, never the same ones back.
        reuse = self._reuse if state.brief.task == "all" else None
        earlier = await reuse.find(state.brief) if reuse is not None else None
        if earlier is not None:
            state.usage[REUSED_FROM] = earlier.search_id
            state.competitors = list(earlier.competitors)
            state.usage[REUSED_COMPETITORS] = True
            return None
        if self._search is None:
            state.notes.insert(at, NO_WEB_SEARCH_NOTE)
            return None
        queries = state.plan.competitor_queries if state.plan is not None else []
        return await asyncio.gather(*(self._search.search(q) for q in queries))

    async def _picks(self, state: SearchState, sites) -> CompetitorPicks | None:
        if self._llm is None:
            return None
        try:
            answer = await self._llm.generate_structured(
                system_prompt=competitor_prompt.system_prompt(self._policy),
                source_data=competitor_prompt.source_data(state.brief, sites, self._policy),
                schema=CompetitorPicks,
            )
        except LLMError as exc:
            logger.warning(
                "customer_search.competitors_model_failed",
                extra={"extra_fields": {"code": exc.code}},
            )
            return None
        return CompetitorPicks.model_validate(answer.value.model_dump())
