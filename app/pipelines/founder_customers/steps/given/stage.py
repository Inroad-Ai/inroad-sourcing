"""A check the founder asked for: the companies are given, not searched for.
They go straight to the research step, which reads and decides as always."""

from __future__ import annotations

from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.customer_search import FoundCustomer


class GivenStage:
    name = "given"

    async def run(self, state: SearchState) -> None:
        state.competitors = []
        state.customers = [
            FoundCustomer(rank=rank, **company.model_dump())
            for rank, company in enumerate(state.brief.check, start=1)
        ]
        state.candidates_seen = len(state.customers)
