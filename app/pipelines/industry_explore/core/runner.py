from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from typing import Protocol

from app.core.logging import exception_fields
from app.pipelines.industry_explore.core.stage import Stage
from app.pipelines.industry_explore.core.state import RefreshState

logger = logging.getLogger(__name__)


class UsageMeter(Protocol):
    def usage(self) -> dict[str, int]: ...


class IndustryRefreshPipeline:
    """Runs the stages in order. A required stage that fails fails the
    refresh (the old version stays published). Any other stage that fails is
    named in `missing` and the rest go on."""

    def __init__(self, stages: Sequence[Stage], *, meters: Sequence[UsageMeter] = ()) -> None:
        self._stages = list(stages)
        self._meters = list(meters)

    async def run(self, state: RefreshState) -> RefreshState:
        for stage in self._stages:
            started = time.perf_counter()
            state.stage = stage.name
            try:
                await stage.run(state)
            except Exception as exc:
                if stage.required:
                    raise
                logger.warning(
                    "industry_refresh.stage_failed",
                    extra={
                        "extra_fields": {
                            "industry": state.industry.slug,
                            "stage": stage.name,
                            **exception_fields(exc),
                        }
                    },
                )
                state.missing.append(stage.name)
            state.timings.append(
                {"stage": stage.name, "ms": round((time.perf_counter() - started) * 1000)}
            )
        for meter in self._meters:
            for key, value in meter.usage().items():
                state.usage[key] = state.usage.get(key, 0) + value
        return state
