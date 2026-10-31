"""Wall-clock timings for the stages of one run, as plain dicts that can be
stored in a run's JSON result. Pure: no I/O."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any


class StageTimings:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._origin = clock()
        self.stages: list[dict[str, Any]] = []

    @contextmanager
    def stage(self, name: str, **attrs: Any) -> Iterator[dict[str, Any]]:
        """Times the block, failed or not. The yielded entry takes attributes
        only known inside it (a cache hit, a result count)."""
        started = self._clock()
        entry: dict[str, Any] = {"stage": name, **attrs}
        try:
            yield entry
        finally:
            entry["at_ms"] = _ms(started - self._origin)
            entry["ms"] = _ms(self._clock() - started)
            self.stages.append(entry)


def _ms(seconds: float) -> int:
    return round(seconds * 1000)
