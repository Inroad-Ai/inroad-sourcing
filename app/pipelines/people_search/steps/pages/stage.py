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

# A page that was read: the result that led to it, its text, and when.
Page = tuple[Hit, str, datetime]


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
        reads = self._policy.reads_for(state.brief.round)
        if self._pages is None or self._llm is None:
            await self._all_hits(state)
        if self._pages is None:
            if state.hits:
                state.notes.append(NO_READER_NOTE)
            return
        taken: list[Hit] = []
        if self._llm is None:
            if self._next_pages(state, taken, reads):
                state.notes.append(MODEL_FAILED_NOTE)
        else:
            await self._read_and_name(state, taken, reads)
            await self._all_hits(state)
        await self._list_companies(state, reads - len(taken))

    @staticmethod
    async def _all_hits(state: SearchState) -> None:
        """Waits for the searches still out."""
        while state.more_hits is not None and not state.cancelled and await state.more_hits():
            pass

    def _next_pages(self, state: SearchState, taken: list[Hit], limit: int) -> list[Hit]:
        """Up to `limit` pages not taken yet. The team page the search found is
        the best source, then events, then articles."""
        urls = {hit.url for hit in taken}
        team_left = self._policy.team_page_reads_for(state.brief.round) - sum(
            hit.kind == "company_site" for hit in taken
        )
        team = [h for h in state.hits if h.kind == "company_site" and h.url not in urls]
        team = team[: max(0, team_left)]
        named = [h for h in state.hits if h.kind in ("event", "article")]
        already = [h for h in taken if h.kind != "company_site"]
        return (team + best_pages(named, state.roles, limit, already))[: max(0, limit)]

    async def _read_and_name(self, state: SearchState, taken: list[Hit], reads: int) -> None:
        """Pages are read as soon as a search finds them, and named in the order
        they arrive: the first one alone, so somebody shows early, then up to a
        few at a time. A slow page holds up the others only when the model calls
        left are too few for part full batches. A stopped search keeps the people
        already named. Fills `taken` with the pages it read."""
        per_call = self._policy.max_pages_per_llm_call
        # Never read a page no model call is left to look at.
        calls_left = max(0, self._budget.max_calls - self._budget.calls)
        most = min(reads, 1 + (calls_left - 1) * per_call) if calls_left else 0
        at_once = asyncio.Semaphore(self._policy.max_reads_at_once)

        async def read(hit: Hit) -> Page | None:
            async with at_once:
                if await state.should_stop():
                    return None
                text = await self._read(hit.url)
                if not text:
                    return None
                state.pages_read += 1
                await state.tell_counts()
                return hit, text, self._clock()

        async def name(batch: list[Page]) -> bool:
            return not await state.should_stop() and await self._name_batch(state, batch)

        def search_on() -> asyncio.Task[bool] | None:
            more = state.more_hits
            return asyncio.ensure_future(more()) if more is not None else None

        reading: list[asyncio.Task[Page | None]] = []
        waiting: list[Page] = []
        naming: asyncio.Task[bool] | None = None
        searching = search_on()
        batch_size = 1
        try:
            while True:
                limit = min(most, self._policy.max_reads_while_searching) if searching else most
                for hit in self._next_pages(state, taken, limit - len(taken)):
                    taken.append(hit)
                    reading.append(asyncio.create_task(read(hit)))
                if naming is None and waiting:
                    batch = waiting[:batch_size]
                    # Pages that may still need a call after this one. A batch goes
                    # out part full only while the calls left can hold them all.
                    to_come = len(waiting) - len(batch) + len(reading)
                    to_come += most - len(taken) if searching else 0
                    calls_after = self._budget.max_calls - self._budget.calls - 1
                    if len(batch) == batch_size or to_come <= calls_after * per_call:
                        waiting = waiting[batch_size:]
                        batch_size = per_call
                        naming = asyncio.create_task(name(batch))
                pending = [t for t in (*reading, searching, naming) if t is not None]
                if not pending:
                    return
                done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                waiting += [p for t in reading if t in done and (p := t.result()) is not None]
                reading = [t for t in reading if t not in done]
                if searching is not None and searching in done:
                    searching = search_on() if searching.result() else None
                if naming is not None and naming in done:
                    if not naming.result():
                        return
                    naming = None
        finally:
            left = [t for t in (*reading, searching, naming) if t is not None]
            for task in left:
                task.cancel()
            await asyncio.gather(*left, return_exceptions=True)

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
