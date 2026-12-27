"""Step 4.2: the plan's web searches for company types (news, funding,
growth). It only collects results; the one model call that reads them is in
named.py."""

from __future__ import annotations

from app.pipelines.founder_customers.core.searches import WEB_SEARCH
from app.pipelines.founder_customers.shared.result_items import (
    ResultItem,
    round_robin,
    search_items,
)
from app.pipelines.founder_customers.shared.web_search import WebSearch
from app.pipelines.founder_customers.steps.companies.sources.base import LeadContext


def web_queries(context: LeadContext) -> list[tuple[str, str]]:
    return round_robin(
        [(t.id, t.plan.web_queries) for t in context.types],
        context.policy.max_customer_web_searches,
    )


class WebResults:
    def __init__(self, search: WebSearch | None) -> None:
        self._search = search

    async def results(self, context: LeadContext) -> list[ResultItem]:
        if self._search is None or not context.plan.is_on(WEB_SEARCH):
            return []
        await context.web_turn()
        items = await search_items(self._search, web_queries(context))
        return items[: context.policy.max_lead_results]
