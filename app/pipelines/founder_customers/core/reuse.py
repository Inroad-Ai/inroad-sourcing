"""A repeat search for the same product: the competitors depend only on the
product, the customer types and where, so when those are exactly what an
earlier completed search of the same caller had, they are read back instead
of searching the web for them again. The plan is not reused: a repeat search
is often a founder asking for more, and the same customer queries would bring
back the companies already found. What the founder already found and excludes
may change between searches; the competitor stage reads neither, so neither
is compared. Pure: the reader is steps/plan/earlier.py."""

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

# In the run's usage: the id of the search the competitors came from.
REUSED_FROM = "reused_from"
REUSED_COMPETITORS = "reused_competitors"

# The parts of the brief the competitor stage reads.
_SAME_PARTS = ("product", "customer_types", "where")


@dataclass(frozen=True)
class EarlierSearch:
    search_id: str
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
    competitors: Sequence[Any],
    brief: CustomerSearchBrief,
    policy: CustomerSearchPolicy,
) -> EarlierSearch | None:
    """What may be reused from a stored search, or None: at least one
    competitor other than the founder's own product."""
    try:
        found = [FoundCompetitor.model_validate(c) for c in competitors]
    except ValidationError:
        return None
    own = brief.product.name.casefold()
    found = [c for c in found if c.name.casefold() != own]
    if not found:
        return None
    return EarlierSearch(search_id=search_id, competitors=found[: policy.max_competitors])
