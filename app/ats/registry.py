"""Provider -> adapter lookup. Adding a provider is a module plus a line
here; nothing in the orchestrator names a provider."""

from __future__ import annotations

from app.ats.ashby import AshbyAdapter
from app.ats.base import JobBoardAdapter
from app.ats.greenhouse import GreenhouseAdapter
from app.ats.icims import IcimsAdapter
from app.ats.lever import LeverAdapter
from app.ats.recruitee import RecruiteeAdapter
from app.ats.smartrecruiters import SmartRecruitersAdapter
from app.ats.workable import WorkableAdapter
from app.ats.workday import WorkdayAdapter
from app.domain.job_board import JobProvider


def default_adapters() -> dict[JobProvider, JobBoardAdapter]:
    adapters: list[JobBoardAdapter] = [
        GreenhouseAdapter(),
        LeverAdapter(),
        AshbyAdapter(),
        SmartRecruitersAdapter(),
        WorkableAdapter(),
        RecruiteeAdapter(),
        WorkdayAdapter(),
        IcimsAdapter(),
    ]
    return {adapter.provider: adapter for adapter in adapters}
