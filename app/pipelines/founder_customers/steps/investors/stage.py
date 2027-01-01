"""Who funded the founder's competitors. One funding news search for each of
the top competitors, one model call that reads every result together, and
the investors our own portfolio lists already know. Runs with the customer
searches, never before them, and never fails the search."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from typing import Protocol

from app.domain.llm import LLMError, StructuredLLMProvider
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.state import SearchState, known_competitors
from app.pipelines.founder_customers.schemas.customer_search import (
    FoundCompetitor,
)
from app.pipelines.founder_customers.schemas.investors import InvestorPicks
from app.pipelines.founder_customers.shared.model_calls import ask, data_room
from app.pipelines.founder_customers.shared.web_search import WebSearch
from app.pipelines.founder_customers.steps.competitors.results import site_domain
from app.pipelines.founder_customers.steps.investors import prompt as investor_prompt
from app.pipelines.founder_customers.steps.investors.results import news_query, news_results
from app.pipelines.founder_customers.steps.investors.rules import (
    Backing,
    backings_from_picks,
    backings_from_portfolios,
    merge_investors,
)

logger = logging.getLogger(__name__)

NONE_FOUND_NOTE = "No investor in your competitors was found in funding news."


class PortfolioLists(Protocol):
    async def listed(self, domains: Sequence[str]) -> Mapping[str, list[tuple[str, str]]]:
        """(investor name, portfolio page) for each domain an investor lists."""
        ...


class InvestorStage:
    name = "investors"

    def __init__(
        self,
        search: WebSearch | None,
        llm: StructuredLLMProvider | None,
        portfolios: PortfolioLists | None,
        policy: CustomerSearchPolicy,
    ) -> None:
        self._search = search
        self._llm = llm
        self._portfolios = portfolios
        self._policy = policy

    async def run(self, state: SearchState) -> None:
        if state.brief.task == "investors":
            found = known_competitors(state.brief)
        else:
            found = await state.known_competitors()
        competitors = found[: self._policy.max_investor_competitors]
        if not competitors:
            return
        listed, picked = await asyncio.gather(
            self._from_portfolios(competitors), self._from_news(state, competitors)
        )
        state.investors = merge_investors([*listed, *picked], limit=self._policy.max_investors)
        if not state.investors and self._search is not None:
            state.notes.append(NONE_FOUND_NOTE)

    async def _from_portfolios(self, competitors: list[FoundCompetitor]) -> list[Backing]:
        if self._portfolios is None:
            return []
        domain_of = {c.website: domain for c in competitors if (domain := site_domain(c.website))}
        try:
            listed = await self._portfolios.listed(list(domain_of.values()))
        except Exception as exc:  # noqa: BLE001 - our own lists are a bonus, news still runs
            logger.warning(
                "customer_search.portfolios_failed",
                extra={"extra_fields": {"error": type(exc).__name__}},
            )
            return []
        return backings_from_portfolios(competitors, listed, domain_of)

    async def _from_news(
        self, state: SearchState, competitors: list[FoundCompetitor]
    ) -> list[Backing]:
        if self._search is None or self._llm is None:
            return []
        hit_lists = await asyncio.gather(*(self._search.search(news_query(c)) for c in competitors))
        results = news_results(
            competitors,
            hit_lists,
            per_competitor=self._policy.max_investor_results,
            snippet_chars=self._policy.max_investor_snippet_chars,
        )
        if not results:
            return []
        room = data_room(
            investor_prompt.SYSTEM_PROMPT,
            InvestorPicks,
            max_input=self._policy.investor_max_input,
        )
        data, sent = investor_prompt.source_data(
            results, title_chars=self._policy.max_title_chars, max_bytes=room
        )
        if not sent:
            return []
        try:
            picks = await ask(
                self._llm,
                system_prompt=investor_prompt.SYSTEM_PROMPT,
                source_data=data,
                schema=InvestorPicks,
                rate_limit_wait=self._policy.rate_limit_wait_seconds,
            )
        except LLMError as exc:
            logger.warning(
                "customer_search.investors_model_failed",
                extra={"extra_fields": {"code": exc.code}},
            )
            return []
        return backings_from_picks(picks.investors, sent, own_name=state.brief.product.name)
