"""Stage 3 (AI 2): reads the team pages the search found, then the best event
and article pages, and one model call per few pages lists the people they
name. Code keeps a person only when the exact name is on the page (rules.py).
"Top 10" pages give companies, by code."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime

from app.core.settings import settings
from app.domain.llm import (
    LLMBudgetExceededError,
    LLMCallBudget,
    LLMError,
    StructuredLLMProvider,
)
from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.state import Hit, SearchState
from app.pipelines.people_search.shared.founder_helpers import PageReads, ask, data_room
from app.pipelines.people_search.steps.pages import prompt as page_prompt
from app.pipelines.people_search.steps.pages.prompt import PagePeople, ReadPage
from app.pipelines.people_search.steps.pages.rules import companies_in_list, plain_lines, to_person
from app.pipelines.people_search.steps.search.rules import best_pages

logger = logging.getLogger(__name__)

NO_READER_NOTE = "No page was read, because page reading is not set up."
MODEL_FAILED_NOTE = "Some pages could not be read for names, because the model was unavailable."
PARTIAL_NOTE = "partial: the search stopped at its limit and kept what it found."


def _now() -> datetime:
    return datetime.now(UTC)


class PagesStage:
    name = "pages"

    def __init__(
        self,
        pages: PageReads | None,
        llm: StructuredLLMProvider | None,
        llm_budget: LLMCallBudget,
        policy: PeopleSearchPolicy,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self._pages = pages
        self._llm = llm
        self._budget = llm_budget
        self._policy = policy
        self._clock = clock

    async def run(self, state: SearchState) -> None:
        if self._pages is None:
            if state.hits:
                state.notes.append(NO_READER_NOTE)
            return
        round_ = state.brief.round
        reads = self._policy.reads_for(round_)
        per_call = self._policy.max_pages_per_llm_call
        # The team page the search found is the best source, then events, then articles.
        team = [h for h in state.hits if h.kind == "company_site"]
        team = team[: self._policy.team_page_reads_for(round_)]
        named = [h for h in state.hits if h.kind in ("event", "article")]
        people_hits = team + best_pages(named, state.roles, reads)
        if self._llm is None:
            if people_hits:
                state.notes.append(MODEL_FAILED_NOTE)
            people_hits = []
        # Never read a page no model call is left to look at.
        calls_left = max(0, self._budget.max_calls - self._budget.calls)
        people_hits = people_hits[: min(reads, calls_left * per_call)]

        await self._read_and_name(state, people_hits, per_call)
        await self._list_companies(state, reads - len(people_hits))

    async def _read_and_name(self, state: SearchState, hits: list[Hit], per_call: int) -> None:
        """Pages are read together and named a few at a time in the order they
        arrive: a slow page holds up nothing, people show up as the search
        goes, and a stopped search keeps the ones already named."""
        at_once = asyncio.Semaphore(self._policy.max_reads_at_once)

        async def read(hit: Hit) -> tuple[Hit, str, datetime] | None:
            async with at_once:
                if await state.should_stop():
                    return None
                text = await self._read(hit.url)
                return (hit, text, self._clock()) if text else None

        reading = [asyncio.create_task(read(hit)) for hit in hits]
        waiting: list[tuple[Hit, str, datetime]] = []
        try:
            for done, arrived in enumerate(asyncio.as_completed(reading), start=1):
                page = await arrived
                if page is not None:
                    waiting.append(page)
                if len(waiting) < per_call and done < len(reading):
                    continue
                batch, waiting = waiting[:per_call], waiting[per_call:]
                if batch and (
                    await state.should_stop() or not await self._name_batch(state, batch)
                ):
                    return
        finally:
            for task in reading:
                task.cancel()
            await asyncio.gather(*reading, return_exceptions=True)

    async def _read(self, url: str) -> str | None:
        """The page's text, or None when it fails or is too slow."""
        assert self._pages is not None
        try:
            async with asyncio.timeout(self._policy.page_read_seconds):
                return await self._pages.read(url)
        except TimeoutError:
            logger.info("people_search.page_too_slow", extra={"extra_fields": {"url": url}})
            return None

    async def _name_batch(self, state: SearchState, batch: list[tuple[Hit, str, datetime]]) -> bool:
        if not await self._name_people(state, batch):
            return False
        self._mark_team_pages_read(state, batch)
        await state.share_found()
        return True

    @staticmethod
    def _mark_team_pages_read(state: SearchState, batch: list[tuple[Hit, str, datetime]]) -> None:
        hosts = {hit.host for hit, _, _ in batch if hit.kind == "company_site"}
        for company in state.companies:
            if company.domain in hosts:
                company.team_page_read = True

    async def _name_people(
        self, state: SearchState, batch: list[tuple[Hit, str, datetime]]
    ) -> bool:
        assert self._llm is not None
        pages = [
            ReadPage(
                i + 1,
                hit.url,
                # Menus, images and links cut away first: the names come sooner.
                plain_lines(text)[: self._policy.max_page_chars],
                "team page" if hit.kind == "company_site" else "page",
            )
            for i, (hit, text, _) in enumerate(batch)
        ]
        system = page_prompt.system_prompt(self._policy)
        room = data_room(system, PagePeople, max_input=settings.llm_max_input_tokens)
        looking_for = state.brief.who + (f" ({', '.join(state.roles)})" if state.roles else "")
        try:
            answer = await ask(
                self._llm,
                system_prompt=system,
                source_data=page_prompt.source_data(
                    looking_for,
                    pages,
                    max_bytes=room,
                    topics=state.plan.topics if state.plan else (),
                    why=state.brief.why,
                ),
                schema=PagePeople,
                rate_limit_wait=self._policy.rate_limit_wait_seconds,
            )
        except LLMError as exc:
            logger.warning(
                "people_search.pages_model_failed", extra={"extra_fields": {"code": exc.code}}
            )
            state.notes.append(
                PARTIAL_NOTE if isinstance(exc, LLMBudgetExceededError) else MODEL_FAILED_NOTE
            )
            return False
        on_page: dict[int, list[str]] = {}
        for named in answer.people:
            on_page.setdefault(named.page, []).append(" ".join(named.name.split()))
        for named in answer.people:
            if not 1 <= named.page <= len(batch):
                state.removed["unknown_page"] += 1
                continue
            hit, text, seen_at = batch[named.page - 1]
            person = to_person(
                named,
                hit,
                text,
                seen_at=seen_at,
                max_quote_chars=self._policy.max_quote_chars,
                others=on_page.get(named.page, []),
            )
            if person is None:
                state.removed["name_not_on_page"] += 1
                continue
            state.people.append(person)
        return True

    async def _list_companies(self, state: SearchState, reads_left: int) -> None:
        assert self._pages is not None
        room = self._policy.max_companies_per_round - len(state.companies)
        known = {c.domain for c in state.companies} | {d.lower() for d in state.brief.skip_domains}
        for hit in [h for h in state.hits if h.kind == "list"][: max(0, reads_left)]:
            if room <= 0 or await state.should_stop():
                return
            text = await self._read(hit.url)
            if not text:
                continue
            for company in companies_in_list(hit, text, limit=room + len(known)):
                if company.domain in known or room <= 0:
                    continue
                known.add(company.domain)
                state.companies.append(company)
                room -= 1
