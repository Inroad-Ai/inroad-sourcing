from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.schemas.customer_search import (
    CustomerSearchBrief,
    FoundCompetitor,
)
from app.pipelines.founder_customers.schemas.plan import TypePlan
from app.pipelines.founder_customers.steps.companies.leads import Lead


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
    competitors: list[FoundCompetitor]
    # ISO codes when the founder named countries; empty means anywhere.
    countries: list[str]
    policy: CustomerSearchPolicy


class LeadSource(Protocol):
    """`name` is how the source appears in notes. A source returns what it
    found and never raises for a provider or network failure; it says so in
    `failed` instead."""

    name: str
    failed: bool

    async def find(self, context: LeadContext) -> list[Lead]: ...
