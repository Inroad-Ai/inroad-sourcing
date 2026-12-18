from __future__ import annotations

from typing import Protocol

from app.pipelines.people_search.core.state import SearchState


class Stage(Protocol):
    """One step of a people search. `name` appears in the run's timings.
    A stage adds a note instead of raising."""

    name: str

    async def run(self, state: SearchState) -> None: ...
