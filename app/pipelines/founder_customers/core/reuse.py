"""A repeat search for the same product: the plan and the competitors depend
only on the product, the customer types and where, so when those are exactly
what an earlier completed search of the same caller had, both are read back
instead of asking the model and web search again. What the founder already
found and excludes may change between searches; neither is read by the plan
or the competitor stage, so neither is compared. Pure: the reader is
steps/plan/earlier.py."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import ValidationError

from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.schemas.customer_search import (
    CustomerSearchBrief,
    FoundCompetitor,
)
from app.pipelines.founder_customers.schemas.plan import SearchPlan

# In the run's usage: the id of the search the plan and competitors came from.
REUSED_FROM = "reused_from"
REUSED_PLAN = "reused_plan"
REUSED_COMPETITORS = "reused_competitors"

# The parts of the brief the plan and the competitor stage read.
_SAME_PARTS = ("product", "customer_types", "where")


@dataclass(frozen=True)
class EarlierSearch:
    search_id: str
    plan: SearchPlan
    competitors: list[FoundCompetitor]


class Reuse(Protocol):
    """Finds the earlier search to reuse, the same answer for every stage."""

    async def find(self, brief: CustomerSearchBrief) -> EarlierSearch | None: ...


def same_product(brief: CustomerSearchBrief) -> dict[str, Any]:
    """What an earlier brief must equal, part by part, as it is stored."""
    stored = brief.model_dump(mode="json")
    return {part: stored[part] for part in _SAME_PARTS}


def earlier_search(
    search_id: str,
    plan: Any,
    competitors: Sequence[Any],
    brief: CustomerSearchBrief,
    policy: CustomerSearchPolicy,
) -> EarlierSearch | None:
    """What may be reused from a stored search, or None: only a plan the
    model made (a fallback plan is worth asking the model again) and at
    least one competitor."""
    try:
        parsed = SearchPlan.model_validate(plan)
        found = [FoundCompetitor.model_validate(c) for c in competitors]
    except ValidationError:
        return None
    own = brief.product.name.casefold()
    found = [c for c in found if c.name.casefold() != own]
    if parsed.source != "model" or not found:
        return None
    return EarlierSearch(
        search_id=search_id, plan=parsed, competitors=found[: policy.max_competitors]
    )
