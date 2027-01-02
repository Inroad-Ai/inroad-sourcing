"""Every outside source sourcing reads, with its runs: the scheduled ones from
intake_runs, and the ones read company by company from the provider attempts."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from arq.cron import CronJob
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_panel import queries
from app.admin_panel.reasons import reason_text, with_text
from app.core.settings import settings
from app.jobs.intake_runs import source_of

# (attempt table, provider) -> name and switches. Read when a company is, not on a schedule.
ON_DEMAND = {
    ("signal_provider_attempts", "first_party"): (
        "Company websites: news and signals",
        ("signal_collection_enabled", "signal_provider_first_party_enabled"),
    ),
    ("signal_provider_attempts", "gdelt"): (
        "GDELT news",
        ("signal_collection_enabled", "signal_provider_gdelt_enabled"),
    ),
    ("people_provider_attempts", "first_party"): (
        "Company websites: team pages",
        ("people_collection_enabled", "people_provider_first_party_enabled"),
    ),
}
_NO_RUNS: dict[str, Any] = {
    "runs": 0,
    "succeeded": 0,
    "partial": 0,
    "failed": 0,
    "last_started_at": None,
    "last_status": None,
    "last_reason": None,
    "last_counts": {},
    "last_success_at": None,
}


def schedule_text(job: CronJob) -> str:
    def size(value: Any) -> int:
        return 1 if isinstance(value, int) else len(value)

    if job.day is not None:
        return "Monthly"
    if job.weekday is not None:
        return "Weekly"
    if job.hour is None:
        times = size(job.minute) if job.minute is not None else 60
        return "Every hour" if times == 1 else f"Every {60 // times} minutes"
    hours = size(job.hour)
    return "Daily" if hours == 1 else f"Every {24 // hours} hours"


def _state(enabled: bool, key: str, worker: dict[str, bool] | None) -> str:
    """The worker's own word wins: it can run with other switches than this API."""
    if worker is None:
        return "on" if enabled else "off"
    if key in worker:
        return "on" if worker[key] else "off"
    return "not_scheduled" if enabled else "off"


async def every_source(
    db: AsyncSession, start: datetime, worker: dict[str, bool] | None
) -> list[dict[str, Any]]:
    from app.jobs.worker import WorkerSettings

    stats = await queries.intake_run_stats(db, start)
    reasons = await queries.intake_run_reasons(db, start)
    rows = []
    for job in WorkerSettings.cron_jobs:
        source = source_of(job)
        if source is not None:
            rows.append(
                {
                    **_NO_RUNS,
                    **stats.get(source.key, {}),
                    "key": source.key,
                    "label": source.label,
                    "group": source.group,
                    "state": _state(source.enabled, source.key, worker),
                    "schedule": schedule_text(job),
                    "reasons": with_text(reasons.get(source.key, [])),
                }
            )
    for table in dict.fromkeys(table for table, _ in ON_DEMAND):
        found = await queries.attempt_stats(db, table, start)
        why = await queries.attempt_reasons(db, table, start)
        for (owner, provider), (label, flags) in ON_DEMAND.items():
            if owner == table:
                rows.append(
                    {
                        **_NO_RUNS,
                        **found.get(provider, {}),
                        "key": f"{table}:{provider}",
                        "label": label,
                        "group": "Read for each company",
                        "state": "on" if all(getattr(settings, f) for f in flags) else "off",
                        "schedule": "When a company is read",
                        "reasons": with_text(why.get(provider, [])),
                    }
                )
    for row in rows:
        row["last_reason_text"] = reason_text(row["last_reason"]) if row["last_reason"] else None
    return sorted(rows, key=lambda row: (row["state"] != "on", row["group"], row["label"]))
