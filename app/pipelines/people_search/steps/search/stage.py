"""Stage 2: the round's searches through Olostep. Every result is sorted by
code (rules.py). Team pages become companies for inroad-api to read; events
and articles go to the page stage."""

from __future__ import annotations

import asyncio

from app.domain.web_provider import SearchHit
from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.state import Hit, SearchState
from app.pipelines.people_search.shared.founder_helpers import WebSearch
from app.pipelines.people_search.steps.plan.rules import early_queries, round_queries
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
# Pages read for names. A "Top 10" list only gives companies.
NAMES_PEOPLE = ("company_site", "event", "article")

Results = asyncio.Task[list[SearchHit]]


class SearchStage:
    name = "search"

    def __init__(self, search: WebSearch | None, policy: PeopleSearchPolicy) -> None:
        self._search = search
        self._policy = policy
        # Searches sent before the plan, by their words.
        self._early: dict[str, Results] = {}
        # Searches not back yet, in the order they were sent.
        self._out: list[Results] = []
        self._seen: set[str] = set()

    async def begin(self, state: SearchState) -> None:
        """Before the plan: a few of the round's searches go out in the user's
        own words, so the first pages are known when the plan is."""
        queries = early_queries(state.brief, self._policy)
        if self._search is None or not queries or await state.should_stop():
            return
        self._early = {q.lower(): self._send(q) for q in queries}

    async def run(self, state: SearchState) -> None:
        """Ends as soon as one search gave a page to read. The rest are taken
        through `state.more_hits` while the pages are read."""
        if state.plan is None:
            return
        if self._search is None:
            state.notes.append(NO_WEB_SEARCH_NOTE)
            return
        if await state.should_stop():
            return
        queries = round_queries(state.plan, state.brief.round, state.place, self._policy)
        left = self._policy.searches_for(state.brief.round) - len(self._early)
        planned = [q for q in queries if q.lower() not in self._early][:left]
        # Together, since one after another they take most of a minute.
        self._out = [*self._early.values(), *(self._send(q) for q in planned)]
        self._early = {}

        async def more_hits() -> bool:
            return await self._next(state)

        state.more_hits = more_hits
        while await more_hits():
            if any(hit.kind in NAMES_PEOPLE for hit in state.hits):
                return

    async def close(self) -> None:
        """Cancels the searches nobody waits for any more."""
        tasks = [*self._early.values(), *self._out]
        self._early, self._out = {}, []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _send(self, query: str) -> Results:
        assert self._search is not None
        return asyncio.create_task(self._search.search(query + NOT_LINKEDIN))

    async def _next(self, state: SearchState) -> bool:
        assert self._search is not None
        if not self._out:
            return False
        done, _ = await asyncio.wait(self._out, return_when=asyncio.FIRST_COMPLETED)
        back = [task for task in self._out if task in done]
        self._out = [task for task in self._out if task not in done]
        for task in back:
            self._sort(state, task.result())
        state.searches_done += len(back)
        self._companies(state)
        if not self._out and self._search.is_down:
            state.notes.append(SEARCH_DOWN_NOTE)
        await state.tell_counts()
        return True

    def _sort(self, state: SearchState, results: list[SearchHit]) -> None:
        for result in results:
            if page_key(result.url) in self._seen:
                continue
            self._seen.add(page_key(result.url))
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

    def _companies(self, state: SearchState) -> None:
        """Safe to call again as more searches come back."""
        skip = {d.lower() for d in state.brief.skip_domains}
        domains = {c.domain for c in state.companies}
        for hit in state.hits:
            if len(state.companies) >= self._policy.max_companies_per_round:
                break
            if hit.kind != "company_site" or hit.host in domains or hit.host in skip:
                continue
            domains.add(hit.host)
            state.companies.append(company_of(hit))
