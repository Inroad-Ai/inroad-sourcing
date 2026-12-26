from __future__ import annotations

from typing import Protocol

from app.pipelines.industry_explore.core.state import RefreshState


class Stage(Protocol):
    """One step of an industry refresh. `name` appears in the timings and,
    for a stage that is not required, in the package's `missing` when it
    fails: the other parts still go on."""

    name: str
    required: bool

    async def run(self, state: RefreshState) -> None: ...
