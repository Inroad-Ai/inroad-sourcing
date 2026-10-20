"""Provider -> adapter lookup. Adding a provider is a module plus a line
here; nothing in the orchestrator names a provider."""

from __future__ import annotations

from app.ats.ashby import AshbyAdapter
from app.ats.base import JobBoardAdapter
from app.ats.greenhouse import GreenhouseAdapter
from app.ats.lever import LeverAdapter
from app.domain.job_board import JobProvider


def default_adapters() -> dict[JobProvider, JobBoardAdapter]:
    adapters: list[JobBoardAdapter] = [GreenhouseAdapter(), LeverAdapter(), AshbyAdapter()]
    return {adapter.provider: adapter for adapter in adapters}
