from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.pipelines.people_search.schemas.plan import SearchPlan
from app.pipelines.people_search.schemas.search import (
    FoundCompany,
    FoundPerson,
    PeopleSearchBrief,
    SourceKind,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Hit:
    """One web search result, sorted by code into a kind."""

    url: str
    host: str
    title: str
    snippet: str
    kind: SourceKind


@dataclass
class SearchState:
    """What the stages read and add to, in order."""

    brief: PeopleSearchBrief
    plan: SearchPlan | None = None
    # The place this round searches, and the roles a title must match.
    place: str | None = None
    roles: list[str] = field(default_factory=list)
    hits: list[Hit] = field(default_factory=list)
    companies: list[FoundCompany] = field(default_factory=list)
    people: list[FoundPerson] = field(default_factory=list)
    removed: Counter[str] = field(default_factory=Counter)
    notes: list[str] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    timings: list[dict[str, Any]] = field(default_factory=list)
    needs_detail: bool = False
    # The caller asked to stop: no further searches, reads or model calls.
    cancelled: bool = False
    # The time limit was reached: what was found so far is the result.
    out_of_time: bool = False
    stop_requested: Callable[[], Awaitable[bool]] | None = None
    share: Callable[[], Awaitable[None]] | None = None
    # Waits for the next web search still out and adds its hits. False when
    # none is left. Set by the search stage, used by the pages stage.
    more_hits: Callable[[], Awaitable[bool]] | None = None
    # What is done so far, for the live counts.
    searches_done: int = 0
    pages_read: int = 0
    tell: Callable[[], Awaitable[None]] | None = None

    @property
    def stopped(self) -> bool:
        return self.needs_detail

    async def should_stop(self) -> bool:
        """Asked before each call that costs something."""
        if not self.cancelled and self.stop_requested is not None:
            try:
                self.cancelled = await self.stop_requested()
            except Exception:  # noqa: BLE001 - not knowing is not a reason to stop
                logger.warning("people_search.stop_unreadable")
        return self.cancelled

    async def share_found(self) -> None:
        """Lets the caller see the people found so far."""
        if self.share is not None:
            await self.share()

    async def tell_counts(self) -> None:
        """Lets the caller see how much was searched and read so far."""
        if self.tell is not None:
            await self.tell()
