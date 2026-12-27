"""Communities and people: the plan's web searches for those types, and
one model call that picks the groups and people the results name. Links come
from the results, never from the model."""

from __future__ import annotations

import logging

from app.core.settings import settings
from app.domain.llm import LLMError, StructuredLLMProvider
from app.pipelines.founder_customers.core import searches
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.groups import GroupPicks
from app.pipelines.founder_customers.shared.model_calls import ask, data_room
from app.pipelines.founder_customers.shared.result_items import round_robin, search_items
from app.pipelines.founder_customers.shared.web_search import WebSearch
from app.pipelines.founder_customers.steps.groups import prompt as group_prompt
from app.pipelines.founder_customers.steps.groups.rules import allowed_results, groups_from_picks

logger = logging.getLogger(__name__)

NO_WEB_SEARCH_NOTE = "Groups and people were not searched, because web search is not set up."
SEARCH_DOWN_NOTE = "Groups and people were not searched: web search did not answer this time."
NONE_FOUND_NOTE = "No group or person was found in the web search results."
MODEL_FAILED_NOTE = "Groups and people could not be picked, because the model was unavailable."


class GroupStage:
    name = "groups"

    def __init__(
        self,
        search: WebSearch | None,
        llm: StructuredLLMProvider | None,
        policy: CustomerSearchPolicy,
    ) -> None:
        self._search = search
        self._llm = llm
        self._policy = policy

    async def run(self, state: SearchState) -> None:
        types = [t for t in state.brief.customer_types if t.kind in ("community", "person")]
        if not types or state.plan is None or not state.plan.is_on(searches.COMMUNITIES):
            return
        if self._search is None:
            state.notes.append(NO_WEB_SEARCH_NOTE)
            return
        if self._llm is None:
            # Nothing could read the results, so don't pay for the searches.
            state.notes.append(MODEL_FAILED_NOTE)
            return
        planned = {entry.id: entry.web_queries for entry in state.plan.customer_types}
        queries = round_robin(
            [(t.id, planned.get(t.id, [])) for t in types], self._policy.max_group_searches
        )
        await state.web_turn()
        items = allowed_results(await search_items(self._search, queries))
        items = items[: self._policy.max_group_results]
        state.candidates_seen += len(items)
        if not items:
            state.notes.append(SEARCH_DOWN_NOTE if self._search.is_down else NONE_FOUND_NOTE)
            return
        system = group_prompt.system_prompt(self._policy)
        room = data_room(system, GroupPicks, max_input=settings.llm_max_input_tokens)
        data, sent = group_prompt.source_data(
            state.brief, types, items, max_bytes=room, policy=self._policy
        )
        try:
            answer = await ask(
                self._llm,
                system_prompt=system,
                source_data=data,
                schema=GroupPicks,
                rate_limit_wait=self._policy.rate_limit_wait_seconds,
            )
        except LLMError as exc:
            logger.warning(
                "customer_search.groups_model_failed", extra={"extra_fields": {"code": exc.code}}
            )
            state.notes.append(MODEL_FAILED_NOTE)
            return
        found = groups_from_picks(
            answer.groups,
            results=sent,
            kinds={t.id: t.kind for t in types},
            max_quote_chars=self._policy.max_quote_chars,
            limit=self._policy.max_groups,
        )
        state.customers += found
        if not found:
            state.notes.append(NONE_FOUND_NOTE)
