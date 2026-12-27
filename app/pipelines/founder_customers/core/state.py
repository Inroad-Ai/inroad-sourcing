from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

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


@dataclass
class SearchState:
    """What the stages read and add to, in order. A stage only appends or
    narrows what earlier stages left; it never resets another stage's work."""

    brief: CustomerSearchBrief
    # Set by the plan stage; every later stage searches only what it says.
    plan: SearchPlan | None = None
    competitors: list[FoundCompetitor] = field(default_factory=list)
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
