from __future__ import annotations

from typing import Protocol

from app.pipelines.founder_customers.core.state import SearchState


class Stage(Protocol):
    """One step of a customer search. `name` appears in the run's timings."""

    name: str

    async def run(self, state: SearchState) -> None: ...
