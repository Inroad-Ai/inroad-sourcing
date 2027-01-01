"""Local places the map did not give: one web search per kind of place and
city, and one model call that picks the places the results name. Names and
links come from the results, never from the model."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from app.core.settings import settings
from app.domain.llm import LLMError, StructuredLLMProvider
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.removed import REMOVED_COMPETITOR, REMOVED_EXCLUDED
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.company_leads import LeadPicks
from app.pipelines.founder_customers.schemas.customer_search import (
    BriefCustomerType,
    FoundCustomer,
    Proof,
)
from app.pipelines.founder_customers.schemas.plan import TypePlan
from app.pipelines.founder_customers.shared.model_calls import ask, data_room
from app.pipelines.founder_customers.shared.result_items import (
    ResultItem,
    round_robin,
    search_items,
)
from app.pipelines.founder_customers.shared.text import is_named, name_key
from app.pipelines.founder_customers.shared.web_search import WebSearch
from app.pipelines.founder_customers.steps.companies import prompt as lead_prompt
from app.pipelines.founder_customers.steps.companies.leads import WEB_SEARCH, Lead
from app.pipelines.founder_customers.steps.companies.rules import leads_from_picks
from app.pipelines.founder_customers.steps.companies.sources.base import CompanyType

logger = logging.getLogger(__name__)

FOUND_NOTE = "Local places in {cities} were looked for on the web instead of the map."
NONE_FOUND_NOTE = "No local place was found on the web in {cities}."
SEARCH_DOWN_NOTE = "Local places could not be looked for on the web: it did not answer this time."
MODEL_FAILED_NOTE = (
    "Local places on the web could not be picked, because the model was unavailable."
)


def place_queries(
    types: Sequence[BriefCustomerType], cities: Sequence[str], limit: int
) -> list[tuple[str, str]]:
    """Every kind of place in the first city, then every kind in the next."""

    def query(name: str, city: str) -> str:
        return name if city.casefold() in name.casefold() else f"{name} in {city}"

    return round_robin([(t.id, [query(t.name, city) for city in cities]) for t in types], limit)


def _customer(lead: Lead) -> FoundCustomer:
    proof = lead.proof
    return FoundCustomer(
        kind="place",
        name=lead.name or "",
        url=f"https://{lead.domain}" if lead.domain else None,
        customer_type=lead.type_id,
        why=f'Named in web results for "{lead.match}".',
        rank=1,
        proof=[Proof(quote=proof.quote, url=proof.url)] if proof else [],
        found_by=[WEB_SEARCH],
    )


class WebPlaces:
    def __init__(
        self,
        search: WebSearch | None,
        llm: StructuredLLMProvider | None,
        policy: CustomerSearchPolicy,
    ) -> None:
        self._search = search
        self._llm = llm
        self._policy = policy

    async def find(
        self, state: SearchState, types: Sequence[BriefCustomerType], cities: Sequence[str]
    ) -> None:
        """Adds what it finds to the state and says how it went. Without a web
        search or a model the map's own note stands."""
        if self._search is None or self._llm is None or not types or not cities:
            return
        where = " and ".join(cities)
        await state.web_turn()
        queries = place_queries(types, cities, self._policy.max_place_web_searches)
        items = await search_items(self._search, queries)
        items = items[: self._policy.max_lead_results]
        if not items:
            down = self._search.is_down
            state.notes.append(SEARCH_DOWN_NOTE if down else NONE_FOUND_NOTE.format(cities=where))
            return
        leads = await self._pick(state, types, items, where)
        if leads is None:
            state.notes.append(MODEL_FAILED_NOTE)
            return
        state.candidates_seen += len(leads)
        found = await self._kept(state, leads)
        state.customers += found
        note = FOUND_NOTE if found else NONE_FOUND_NOTE
        state.notes.append(note.format(cities=where))

    async def _pick(
        self,
        state: SearchState,
        types: Sequence[BriefCustomerType],
        items: Sequence[ResultItem],
        where: str,
    ) -> list[Lead] | None:
        assert self._llm is not None
        system = lead_prompt.system_prompt(self._policy, local=True)
        data, sent, _ = lead_prompt.source_data(
            state.brief,
            [CompanyType(t.id, t.name, t.description, TypePlan(id=t.id)) for t in types],
            items,
            [],
            max_bytes=data_room(system, LeadPicks, max_input=settings.llm_max_input_tokens),
            policy=self._policy,
            where=where,
        )
        try:
            picks = await ask(
                self._llm,
                system_prompt=system,
                source_data=data,
                schema=LeadPicks,
                rate_limit_wait=self._policy.rate_limit_wait_seconds,
            )
        except LLMError as exc:
            logger.warning(
                "customer_search.web_places_model_failed",
                extra={"extra_fields": {"code": exc.code}},
            )
            return None
        return leads_from_picks(
            picks.companies,
            results=sent,
            pages=[],
            type_ids={t.id for t in types},
            max_quote_chars=self._policy.max_quote_chars,
        )

    async def _kept(self, state: SearchState, leads: Sequence[Lead]) -> list[FoundCustomer]:
        """Each place once, without the ones the founder left out."""
        competitors = {name_key(c.name) for c in await state.known_competitors()} - {""}
        excluded = {name_key(n) for n in state.brief.exclude.companies} - {""}
        seen = {name_key(c.name) for c in state.customers}
        kept: list[FoundCustomer] = []
        for lead in leads:
            key = name_key(lead.name or "")
            if not key or key in seen:
                continue
            seen.add(key)
            if is_named(key, excluded):
                state.removed[REMOVED_EXCLUDED] += 1
            elif is_named(key, competitors):
                state.removed[REMOVED_COMPETITOR] += 1
            else:
                kept.append(_customer(lead))
        kept = kept[: self._policy.max_places]
        return [c.model_copy(update={"rank": i}) for i, c in enumerate(kept, start=1)]
