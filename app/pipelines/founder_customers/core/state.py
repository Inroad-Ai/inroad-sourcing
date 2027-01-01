from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.pipelines.founder_customers.core.early import EarlyList
from app.pipelines.founder_customers.schemas.customer_search import (
    CustomerSearchBrief,
    FoundCompetitor,
    FoundCustomer,
    FoundInvestor,
)
from app.pipelines.founder_customers.schemas.plan import SearchPlan
from app.pipelines.founder_customers.steps.companies.leads import Lead
from app.pipelines.founder_customers.steps.research.page_text import PageText

# Shows customers already checked while the search still runs (core/runner.py).
Preview = Callable[[list[FoundCustomer]], Awaitable[None]]


async def no_preview(customers: list[FoundCustomer]) -> None:
    return None


# Shows the competitors and investors found so far (core/runner.py).
MarketPreview = Callable[[], Awaitable[None]]


async def no_market_preview() -> None:
    return None


def _known() -> asyncio.Event:
    event = asyncio.Event()
    event.set()
    return event


def known_competitors(brief: CustomerSearchBrief) -> list[FoundCompetitor]:
    """The competitors the founder already has, as a search returns them."""
    return [FoundCompetitor(**known.model_dump()) for known in brief.known_competitors]


@dataclass
class SearchState:
    """What the stages read and add to, in order. A stage only appends or
    narrows what earlier stages left; it never resets another stage's work."""

    brief: CustomerSearchBrief
    # Set by the plan stage; every later stage searches only what it says.
    plan: SearchPlan | None = None
    competitors: list[FoundCompetitor] = field(default_factory=list)
    # Clear while the competitor stage runs alongside the stage after it
    # (core/runner.py). That stage reads them through known_competitors().
    competitors_known: asyncio.Event = field(default_factory=_known, repr=False, compare=False)
    # Clear until the competitor stage's web searches are answered. The web
    # searches alongside wait for it (web_turn()), so the competitor searches
    # always get their turns at the shared rate limit first.
    competitors_searched: asyncio.Event = field(default_factory=_known, repr=False, compare=False)
    # Where the competitor stage's note goes when stages run alongside it:
    # the notes' length as both started, so theirs never get in ahead.
    competitor_notes_at: int | None = None
    # Who funded those competitors, read from news and portfolio pages.
    investors: list[FoundInvestor] = field(default_factory=list)
    # What the company searches found, before the one list merges them.
    leads: list[Lead] = field(default_factory=list)
    customers: list[FoundCustomer] = field(default_factory=list)
    # What the research step read, by customer url, for the contact step.
    pages: dict[str, list[PageText]] = field(default_factory=dict)
    candidates_seen: int = 0
    # Why candidates were dropped, by reason ("competitor", "chain", ...).
    removed: Counter[str] = field(default_factory=Counter)
    notes: list[str] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    timings: list[dict[str, Any]] = field(default_factory=list)
    preview: Preview = no_preview
    # Every stage calls it as it ends; it only reports a list that grew.
    market_preview: MarketPreview = no_market_preview
    # What is shown before research decides; off unless the runner turns it on.
    early: EarlyList = field(default_factory=EarlyList)

    async def known_competitors(self) -> list[FoundCompetitor]:
        await self.competitors_known.wait()
        return self.competitors

    async def web_turn(self) -> None:
        """Waits until the competitor searches have had their turns."""
        await self.competitors_searched.wait()
