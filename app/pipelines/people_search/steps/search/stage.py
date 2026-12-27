"""Stage 2: the round's searches through Olostep. Every result is sorted by
code (rules.py). Team pages become companies for inroad-api to read; events
and articles go to the page stage."""

from __future__ import annotations

import asyncio

from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.state import Hit, SearchState
from app.pipelines.people_search.shared.founder_helpers import WebSearch
from app.pipelines.people_search.steps.plan.rules import round_queries
from app.pipelines.people_search.steps.search.rules import (
    classify,
    company_of,
    host_of,
    is_directory_host,
    not_a_company,
    page_key,
)

NO_WEB_SEARCH_NOTE = "The web was not searched, because web search is not set up."
# Never read for people, and without this it fills most of the results.
NOT_LINKEDIN = " -site:linkedin.com"
SEARCH_DOWN_NOTE = "Web search did not answer this time."


class SearchStage:
    name = "search"

    def __init__(self, search: WebSearch | None, policy: PeopleSearchPolicy) -> None:
        self._search = search
        self._policy = policy

    async def run(self, state: SearchState) -> None:
        if state.plan is None:
            return
        if self._search is None:
            state.notes.append(NO_WEB_SEARCH_NOTE)
            return
        queries = round_queries(state.plan, state.brief.round, state.place, self._policy)
        seen: set[str] = set()
        if await state.should_stop():
            return
        # Together, since one after another they take most of a minute.
        found = await asyncio.gather(*(self._search.search(q + NOT_LINKEDIN) for q in queries))
        for results in found:
            for result in results:
                if page_key(result.url) in seen:
                    continue
                seen.add(page_key(result.url))
                title, snippet = result.title or "", result.description or ""
                host = host_of(result.url)
                if not_a_company(result.url, title, snippet):
                    state.removed["not_a_company"] += 1
                    continue
                if is_directory_host(host):
                    state.removed["directory_page"] += 1
                    continue
                kind = classify(result.url, title, snippet, state.roles)
                if kind is None:
                    state.removed["not_about_people"] += 1
                    continue
                state.hits.append(Hit(result.url, host, title, snippet, kind))
        if self._search.is_down:
            state.notes.append(SEARCH_DOWN_NOTE)
        self._companies(state)

    def _companies(self, state: SearchState) -> None:
        skip = {d.lower() for d in state.brief.skip_domains}
        domains: set[str] = set()
        for hit in state.hits:
            if hit.kind != "company_site" or hit.host in domains or hit.host in skip:
                continue
            domains.add(hit.host)
            state.companies.append(company_of(hit))
            if len(state.companies) == self._policy.max_companies_per_round:
                break
