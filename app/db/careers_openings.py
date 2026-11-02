"""The JSON boundary for research_runs.careers_openings: the job domain
types never touch JSON directly (same split as app/db/jobs_summary.py)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.domain.job_board import NormalizedJob


@dataclass(frozen=True)
class CareersOpening:
    title: str
    locations: tuple[str, ...]
    url: str


def to_list(jobs: list[NormalizedJob]) -> list[dict[str, Any]] | None:
    """None, not [], when no page was read: nothing to show either way."""
    if not jobs:
        return None
    return [
        {"title": job.title, "locations": list(job.locations), "url": job.source_url}
        for job in jobs
    ]


def from_list(rows: list[dict[str, Any]] | None) -> list[CareersOpening]:
    return [
        CareersOpening(
            title=str(row["title"]),
            locations=tuple(str(place) for place in row.get("locations") or []),
            url=str(row["url"]),
        )
        for row in rows or []
        if row.get("title") and row.get("url")
    ]
