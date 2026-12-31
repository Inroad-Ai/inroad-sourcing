"""Runs the stages that find customers (companies, places, groups and people)
at the same time, then gives their results one order
(shared/ranking.py)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence

from app.pipelines.founder_customers.core import early
from app.pipelines.founder_customers.core.stage import Stage
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.shared.ranking import in_turns

logger = logging.getLogger(__name__)

FAILED_NOTE = "Part of the customer search failed this time: {name}."


class GatherStage:
    name = "customers"

    def __init__(self, stages: Sequence[Stage]) -> None:
        self._stages = list(stages)

    async def run(self, state: SearchState) -> None:
        await asyncio.gather(*(self._run(stage, state) for stage in self._stages))
        state.customers = in_turns(state.customers)

    async def _run(self, stage: Stage, state: SearchState) -> None:
        """One kind failing never costs the others."""
        started = time.perf_counter()
        try:
            await stage.run(state)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "customer_search.stage_crashed",
                extra={"extra_fields": {"stage": stage.name, "error": type(exc).__name__}},
            )
            state.notes.append(FAILED_NOTE.format(name=stage.name))
        await early.gathered(state, stage.name)
        await state.market_preview()
        state.timings.append(
            {"stage": stage.name, "ms": round((time.perf_counter() - started) * 1000)}
        )
