"""One order for customers of different kinds. Scores of different kinds
can't be compared, so the kinds take turns: the best company, the best place,
the best community, the best person, then each second. Pure."""

from __future__ import annotations

from collections.abc import Sequence

from app.pipelines.founder_customers.schemas.customer_search import FoundCustomer

KINDS = ("company", "place", "community", "person")


def in_turns(
    customers: Sequence[FoundCustomer], *, limit_per_kind: int | None = None
) -> list[FoundCustomer]:
    """Each kind ordered by its own ranks, at most `limit_per_kind` of it."""
    by_kind = [
        sorted((c for c in customers if c.kind == kind), key=lambda c: c.rank)[:limit_per_kind]
        for kind in KINDS
    ]
    ordered = [
        group[i]
        for i in range(max((len(g) for g in by_kind), default=0))
        for group in by_kind
        if i < len(group)
    ]
    return [c.model_copy(update={"rank": i + 1}) for i, c in enumerate(ordered)]
