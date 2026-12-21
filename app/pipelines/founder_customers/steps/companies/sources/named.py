"""Companies named on the web and on competitors' customer pages. The web
searches (4.2) and the competitors' customer pages (4.1) are collected at the
same time, then read by one model call that picks the real companies. If one
of them breaks, the other still counts."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from app.core.settings import settings
from app.domain.llm import LLMError, StructuredLLMProvider
from app.pipelines.founder_customers.schemas.company_leads import LeadPicks
from app.pipelines.founder_customers.shared.model_calls import ask, data_room
from app.pipelines.founder_customers.shared.result_items import ResultItem
from app.pipelines.founder_customers.steps.companies import prompt as lead_prompt
from app.pipelines.founder_customers.steps.companies.leads import Lead
from app.pipelines.founder_customers.steps.companies.rules import PageItem, leads_from_picks
from app.pipelines.founder_customers.steps.companies.sources.base import LeadContext
from app.pipelines.founder_customers.steps.companies.sources.competitor_customers import (
    CompetitorCustomers,
)
from app.pipelines.founder_customers.steps.companies.sources.web_results import WebResults

logger = logging.getLogger(__name__)


class NamedLeads:
    name = "named"

    def __init__(
        self,
        web: WebResults,
        competitors: CompetitorCustomers,
        llm: StructuredLLMProvider | None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._web = web
        self._competitors = competitors
        self._llm = llm
        self._sleep = sleep
        self.failed = False
        self.model_failed = False

    async def find(self, context: LeadContext) -> list[Lead]:
        if self._llm is None or not context.types:
            return []
        results, pages = await self._collect(context)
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

    async def _collect(self, context: LeadContext) -> tuple[list[ResultItem], list[PageItem]]:
        results, pages = await asyncio.gather(
            self._web.results(context),
            self._competitors.pages(context),
            return_exceptions=True,
        )
        if isinstance(results, BaseException) or isinstance(pages, BaseException):
            self.failed = True
            for error in (results, pages):
                if isinstance(error, BaseException):
                    logger.warning(
                        "customer_search.named_part_failed",
                        extra={"extra_fields": {"error": type(error).__name__}},
                    )
        return (
            [] if isinstance(results, BaseException) else results,
            [] if isinstance(pages, BaseException) else pages,
        )
