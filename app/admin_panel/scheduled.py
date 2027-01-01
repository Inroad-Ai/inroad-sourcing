"""Combine worker-published schedules with the existing intake run records."""

import builtins
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_panel.queries import scheduled_intake_history
from app.admin_panel.reasons import TEXTS
from app.core.settings import settings
from app.jobs.scheduled import (
    DailyOutcome,
    ScheduledJobsOut,
    ScheduledRun,
    read,
    safe_counts,
)

_EXCEPTION_CLASSES = frozenset(
    name
    for name in dir(builtins)
    if isinstance(value := getattr(builtins, name), type) and issubclass(value, BaseException)
)


def _stored_code(value: str | None) -> str | None:
    if value is None:
        return None
    if (
        value in TEXTS
        or value in _EXCEPTION_CLASSES
        or value == "worker_interrupted"
        or re.fullmatch(r"http_[1-5][0-9]{2}", value)
    ):
        return value
    return "job_failed"


async def scheduled_jobs(db: AsyncSession, redis: Any) -> ScheduledJobsOut:
    result = await read(redis, service="inroad-sourcing", queue=settings.arq_queue_name)
    jobs = {job.source_key: job for job in result.jobs if job.tracking == "intake"}
    if not jobs:
        return result
    timeouts = {str(source): job.timeout_seconds for source, job in jobs.items()}
    recent, daily, stats = await scheduled_intake_history(db, timeouts)
    for job in jobs.values():
        job.history_available = True
    for row in recent:
        job = jobs[row["source"]]
        status = row["status"]
        end = row["finished_at"]
        if status == "interrupted" and end is None:
            end = row["started_at"] + timedelta(seconds=job.timeout_seconds + 30)
        run = ScheduledRun(
            id=str(row["id"]),
            status=status,
            started_at=row["started_at"],
            finished_at=end,
            duration_ms=max(0, int((end - row["started_at"]).total_seconds() * 1000))
            if end
            else None,
            error_code=_stored_code(row["error_code"]),
            counts=safe_counts(row["counts"]),
        )
        job.recent_runs.append(run)
        if job.last_run is None:
            job.last_run = run
    by_day: dict[tuple[str, date], DailyOutcome] = {}
    for row in daily:
        key = (row["source"], row["day"])
        outcome = by_day.setdefault(key, DailyOutcome(day=row["day"]))
        setattr(outcome, row["status"], row["n"])
    for (source, _), outcome in sorted(by_day.items(), key=lambda item: item[0][1]):
        jobs[source].daily_outcomes.append(outcome)
    for row in stats:
        job = jobs[row["source"]]
        setattr(job.counts_24h, row["status"], row["n"])
        if row["last_success_at"]:
            job.last_success_at = row["last_success_at"]
        if row["history_started_at"]:
            job.history_started_at = min(
                row["history_started_at"], job.history_started_at or datetime.now(UTC)
            )
    return result
