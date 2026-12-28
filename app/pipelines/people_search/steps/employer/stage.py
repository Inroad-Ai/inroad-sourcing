"""Last stage, only when the search is about one employer: does each person found
still work there? A talk or an article names people for years after they left, so
each is looked up by name once. Whoever a result shows has left is dropped. The
model points at a result; code keeps its answer only when the words are there."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from app.core.settings import settings
from app.domain.llm import LLMError, StructuredLLMProvider
from app.domain.web_provider import SearchHit
from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.state import SearchState
from app.pipelines.people_search.schemas.search import Employer, FoundPerson
from app.pipelines.people_search.shared.founder_helpers import WebSearch, ask, data_room
from app.pipelines.people_search.steps.employer.prompt import (
    SYSTEM_PROMPT,
    Verdict,
    source_data,
)
from app.pipelines.people_search.steps.search.rules import host_of, is_stop_host
from app.pipelines.people_search.steps.search.stage import NOT_LINKEDIN

logger = logging.getLogger(__name__)

NOT_CHECKED_NOTE = "Whether these people still work there could not be checked this time."
MIN_QUOTE_CHARS = 12
_NOT_WORD = re.compile(r"[\W_]+")


def _squash(text: str | None) -> str:
    return _NOT_WORD.sub("", (text or "").lower())


def _now() -> datetime:
    return datetime.now(UTC)


class EmployerStage:
    name = "employer"

    def __init__(
        self,
        search: WebSearch | None,
        llm: StructuredLLMProvider | None,
        policy: PeopleSearchPolicy,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self._search = search
        self._llm = llm
        self._policy = policy
        self._clock = clock

    async def run(self, state: SearchState) -> None:
        employer = state.brief.employer
        if employer is None:
            return
        asked = [p for p in state.people if _works_at(p, employer) and not _listed(p, employer)]
        for person in state.people:
            if _listed(person, employer):
                person.at_employer = "current"
        asked = asked[: self._policy.max_employer_checks]
        if not asked:
            return
        if self._search is None or self._llm is None:
            state.notes.append(NOT_CHECKED_NOTE)
            return
        for person in asked:
            person.at_employer = "unclear"
        verdicts = await asyncio.gather(*(self._check(state, p, employer) for p in asked))
        for person, verdict in zip(asked, verdicts, strict=True):
            if verdict == "current":
                person.at_employer = "current"
        left = {id(p) for p, verdict in zip(asked, verdicts, strict=True) if verdict == "left"}
        state.people = [p for p in state.people if id(p) not in left]
        state.removed["left_employer"] += len(left)

    async def _check(self, state: SearchState, person: FoundPerson, employer: Employer) -> str:
        hits = await self._look_up(person, employer)
        return await self._judge(state, person, employer, hits) if hits else "unclear"

    async def _look_up(self, person: FoundPerson, employer: Employer) -> list[SearchHit]:
        assert self._search is not None
        hits = await self._search.search(f'"{person.name}" {employer.name}{NOT_LINKEDIN}')
        surname = _squash(person.name.split()[-1])
        about = [
            hit
            for hit in hits
            if not is_stop_host(host_of(hit.url))
            and surname in _squash(f"{hit.title} {hit.description}")
        ]
        return about[: self._policy.max_results_per_check]

    async def _judge(
        self,
        state: SearchState,
        person: FoundPerson,
        employer: Employer,
        hits: Sequence[SearchHit],
    ) -> str:
        assert self._llm is not None
        room = data_room(SYSTEM_PROMPT, Verdict, max_input=settings.llm_max_input_tokens)
        today = self._clock().date()
        try:
            answer = await ask(
                self._llm,
                system_prompt=SYSTEM_PROMPT,
                source_data=source_data(employer, person, hits, today=today, max_bytes=room),
                schema=Verdict,
                rate_limit_wait=self._policy.rate_limit_wait_seconds,
            )
        except LLMError as exc:
            logger.warning(
                "people_search.employer_model_failed", extra={"extra_fields": {"code": exc.code}}
            )
            if NOT_CHECKED_NOTE not in state.notes:
                state.notes.append(NOT_CHECKED_NOTE)
            return "unclear"
        return proven(answer, hits)


def proven(verdict: Verdict, hits: Sequence[SearchHit]) -> str:
    """The verdict, or "unclear" when the result it points at does not say it."""
    if verdict.status == "unclear" or verdict.result is None:
        return "unclear"
    if not 1 <= verdict.result <= len(hits):
        return "unclear"
    hit, quote = hits[verdict.result - 1], _squash(verdict.quote)
    if len(quote) < MIN_QUOTE_CHARS or quote not in _squash(f"{hit.title} {hit.description}"):
        return "unclear"
    return verdict.status


def _works_at(person: FoundPerson, employer: Employer) -> bool:
    if person.org_domain and _on(person.org_domain, employer.domain):
        return True
    label = employer.domain.split(".")[0]
    return bool(person.org) and _squash(person.org) in {_squash(employer.name), _squash(label)}


def _listed(person: FoundPerson, employer: Employer) -> bool:
    """On the employer's own staff page: nothing to look up."""
    return any(
        source.kind == "company_site" and _on(host_of(source.url), employer.domain)
        for source in person.sources
    )


def _on(host: str, domain: str) -> bool:
    host, domain = host.lower().removeprefix("www."), domain.lower()
    return host == domain or host.endswith(f".{domain}")
