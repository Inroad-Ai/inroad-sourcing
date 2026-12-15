"""Companies named on the web and on competitors' customer pages: the plan's
web searches for company types, plus the customer page of the first few
competitors, read by one model call that picks the real companies."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from app.core.settings import settings
from app.domain.llm import LLMError, StructuredLLMProvider
from app.pipelines.founder_customers.schemas.company_leads import LeadPicks
from app.pipelines.founder_customers.schemas.customer_search import FoundCompetitor
from app.pipelines.founder_customers.shared.model_calls import ask, data_room
from app.pipelines.founder_customers.shared.page_reads import PageReads
from app.pipelines.founder_customers.shared.result_items import (
    ResultItem,
    round_robin,
    search_items,
)
from app.pipelines.founder_customers.shared.web_search import WebSearch
from app.pipelines.founder_customers.steps.companies import prompt as lead_prompt
from app.pipelines.founder_customers.steps.companies.customer_pages import (
    customer_names,
    customers_link,
)
from app.pipelines.founder_customers.steps.companies.leads import Lead
from app.pipelines.founder_customers.steps.companies.rules import PageItem, leads_from_picks
from app.pipelines.founder_customers.steps.companies.sources.base import LeadContext

logger = logging.getLogger(__name__)


def web_queries(context: LeadContext) -> list[tuple[str, str]]:
    return round_robin(
        [(t.id, t.plan.web_queries) for t in context.types],
        context.policy.max_customer_web_searches,
    )


class NamedLeads:
    name = "named"

    def __init__(
        self,
        search: WebSearch | None,
        pages: PageReads | None,
        llm: StructuredLLMProvider | None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._search = search
        self._pages = pages
        self._llm = llm
        self._sleep = sleep
        self.failed = False
        self.model_failed = False

    async def find(self, context: LeadContext) -> list[Lead]:
        if self._llm is None or not context.types:
            return []
        results, pages = await asyncio.gather(self._results(context), self._customer_pages(context))
        if not results and not pages:
            return []
        system = lead_prompt.system_prompt(context.policy)
        max_bytes = data_room(system, LeadPicks, max_input=settings.llm_max_input_tokens)
        data, sent_results, sent_pages = lead_prompt.source_data(
            context.brief,
            context.types,
            results,
            pages,
            max_bytes=max_bytes,
            policy=context.policy,
        )
        try:
            picks = await ask(
                self._llm,
                system_prompt=system,
                source_data=data,
                schema=LeadPicks,
                rate_limit_wait=context.policy.rate_limit_wait_seconds,
                sleep=self._sleep,
            )
        except LLMError as exc:
            self.model_failed = True
            logger.warning(
                "customer_search.leads_model_failed",
                extra={"extra_fields": {"code": exc.code}},
            )
            return []
        return leads_from_picks(
            picks.companies,
            results=sent_results,
            pages=sent_pages,
            type_ids={t.id for t in context.types},
            max_quote_chars=context.policy.max_quote_chars,
        )

    async def _results(self, context: LeadContext) -> list[ResultItem]:
        if self._search is None:
            return []
        items = await search_items(self._search, web_queries(context))
        return items[: context.policy.max_lead_results]

    async def _customer_pages(self, context: LeadContext) -> list[PageItem]:
        if self._pages is None:
            return []
        competitors = [c for c in context.competitors if c.website]
        read = await asyncio.gather(
            *(
                self._customer_page(c, context)
                for c in competitors[: context.policy.max_customer_page_competitors]
            )
        )
        pages: list[PageItem] = []
        for found in read:
            if found is not None:
                url, competitor, names = found
                pages.append(PageItem(len(pages) + 1, competitor, url, tuple(names)))
        return pages

    async def _customer_page(
        self, competitor: FoundCompetitor, context: LeadContext
    ) -> tuple[str, str, list[str]] | None:
        assert self._pages is not None
        home = await self._pages.read(competitor.website)
        link = customers_link(home, competitor.website) if home else None
        if link is None:
            return None
        page = await self._pages.read(link)
        if not page:
            return None
        names = customer_names(
            page, link, competitor=competitor.name, limit=context.policy.max_names_per_page
        )
        return (link, competitor.name, names) if names else None
