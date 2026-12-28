from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol

from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.schemas.customer_search import (
    CustomerSearchBrief,
    FoundCompetitor,
)
from app.pipelines.founder_customers.schemas.plan import SearchPlan, TypePlan
from app.pipelines.founder_customers.steps.companies.leads import Lead


async def _go_now() -> None:
    return None


@dataclass(frozen=True)
class CompanyType:
    """One company customer type: the founder's words and the plan's lists."""

    id: str
    name: str
    description: str
    plan: TypePlan


@dataclass(frozen=True)
class LeadContext:
    brief: CustomerSearchBrief
    types: list[CompanyType]
    # Waits for the competitor stage, which runs while the sources start.
    competitors: Callable[[], Awaitable[list[FoundCompetitor]]]
    # ISO codes when the founder named countries; empty means anywhere.
    countries: list[str]
    policy: CustomerSearchPolicy
    # Which searches the plan turned on; every source checks it before it runs.
    plan: SearchPlan = field(default_factory=SearchPlan)
    # Waits for the competitor searches' turns; a web search source awaits it first.
    web_turn: Callable[[], Awaitable[None]] = field(default=_go_now)
    # False while the competitor stage still runs.
    competitors_known: Callable[[], bool] = field(default=lambda: True)
    # Shows finds before the source has finished (core/early.py); None when the
    # early list is off.
    show_early: Callable[[list[Lead]], Awaitable[None]] | None = None


class LeadSource(Protocol):
    """`name` is how the source appears in notes. A source returns what it
    found and never raises for a provider or network failure; it says so in
    `failed` instead."""

    name: str
    failed: bool

    async def find(self, context: LeadContext) -> list[Lead]: ...
