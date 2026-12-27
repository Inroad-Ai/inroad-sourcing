"""Stage 2: competitors, by name only. Runs the plan's competitor searches,
keeps one result per product website, and one model call picks the results
that sell the same kind of product. No competitor page is read. When the
plan was reused from an earlier search (core/reuse.py), so are its
competitors."""

from __future__ import annotations

import asyncio
import logging

from app.domain.llm import LLMError, StructuredLLMProvider
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.reuse import (
    REUSED_COMPETITORS,
    REUSED_FROM,
    Reuse,
)
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.competitors import CompetitorPicks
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
        earlier = await self._reuse.find(state.brief) if self._reuse is not None else None
        # Only with the same earlier plan: these competitors came from its searches.
        if earlier is not None and state.usage.get(REUSED_FROM) == earlier.search_id:
            state.competitors = list(earlier.competitors)
            state.usage[REUSED_COMPETITORS] = True
            return
        # Stages alongside may add notes meanwhile; this one's stays before theirs.
        at = len(state.notes)
        queries = state.plan.competitor_queries if state.plan is not None else []
        if self._search is None:
            state.notes.insert(at, NO_WEB_SEARCH_NOTE)
            return
        hit_lists = await asyncio.gather(*(self._search.search(q) for q in queries))
        website = state.brief.product.website
        sites = rank_sites(
            hit_lists,
            own_domain=site_domain(website) if website else None,
            limit=self._policy.max_competitor_sites,
        )
        if not sites:
            state.notes.insert(at, SEARCH_DOWN_NOTE if self._search.is_down else NO_RESULTS_NOTE)
            return
        picks = await self._picks(state, sites)
        if picks is None:
            state.notes.insert(at, MODEL_FAILED_NOTE)
            return
        state.competitors = competitors_from_picks(
            picks.competitors, sites, own_name=state.brief.product.name, policy=self._policy
        )
        if not state.competitors:
            state.notes.insert(at, NONE_FOUND_NOTE)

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
