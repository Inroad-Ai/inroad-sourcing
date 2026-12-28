"""The company searches. Every source searches at once with the plan's lists
for company types and only collects leads; the one list step (steps/one_list/)
merges, cleans and chooses them."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from functools import partial

from app.pipelines.founder_customers.core import early
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.steps.companies.leads import SOURCE_NAMES, Lead
from app.pipelines.founder_customers.steps.companies.sources.base import (
    CompanyType,
    LeadContext,
    LeadSource,
)

logger = logging.getLogger(__name__)

SOURCE_FAILED_NOTE = "Some sources could not be searched this time: {names}."
MODEL_FAILED_NOTE = (
    "Companies named on the web and on competitors' customer pages could not be read, "
    "because the model was unavailable."
)


def company_types(state: SearchState) -> list[CompanyType]:
    if state.plan is None:
        return []
    plans = {entry.id: entry for entry in state.plan.customer_types}
    return [
        CompanyType(t.id, t.name, t.description, plans[t.id])
        for t in state.brief.customer_types
        if t.kind == "company" and t.id in plans
    ]


class CandidateStage:
    name = "companies"

    def __init__(self, sources: Sequence[LeadSource], policy: CustomerSearchPolicy) -> None:
        self._sources = list(sources)
        self._policy = policy

    async def run(self, state: SearchState) -> None:
        types = company_types(state)
        if not types or state.plan is None:
            return
        where = state.brief.where
        context = LeadContext(
            brief=state.brief,
            types=types,
            competitors=state.known_competitors,
            countries=list(where.countries) if where.scope != "worldwide" else [],
            policy=self._policy,
            plan=state.plan,
            web_turn=state.web_turn,
            competitors_known=state.competitors_known.is_set,
        )
        found = await asyncio.gather(
            *(self._find(slot, source, context, state) for slot, source in enumerate(self._sources))
        )
        leads: list[Lead] = [lead for batch in found for lead in batch]
        state.leads += leads
        state.usage["leads_by_source"] = dict(Counter(lead.source for lead in leads))
        self._notes(state)

    async def _find(
        self, slot: int, source: LeadSource, context: LeadContext, state: SearchState
    ) -> list[Lead]:
        """A source that breaks costs only its own leads, never the search."""
        if state.early.size > 0:
            context = replace(context, show_early=partial(early.add_leads, state, slot))
        try:
            leads = await source.find(context)
        except Exception as exc:  # noqa: BLE001
            source.failed = True
            logger.warning(
                "customer_search.source_crashed",
                extra={"extra_fields": {"source": source.name, "error": type(exc).__name__}},
            )
            return []
        await early.add_leads(state, slot, leads)
        return leads

    def _notes(self, state: SearchState) -> None:
        failed = [s.name for s in self._sources if s.failed]
        if failed:
            names = ", ".join(SOURCE_NAMES.get(n, n) for n in failed)
            state.notes.append(SOURCE_FAILED_NOTE.format(names=names))
        if any(getattr(s, "model_failed", False) for s in self._sources):
            state.notes.append(MODEL_FAILED_NOTE)
