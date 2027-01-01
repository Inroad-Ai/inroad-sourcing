from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from app.pipelines.industry_explore.core.industry_list import Industry
from app.pipelines.industry_explore.core.policy import IndustryRefreshPolicy
from app.pipelines.industry_explore.db.activity import PostRow, RoundRow
from app.pipelines.industry_explore.schemas.package import (
    Company,
    Counts,
    Event,
    IndustryPackage,
    Person,
    PreviewCompany,
    Primer,
    Problem,
)


@dataclass
class RefreshState:
    """What the stages read and add to, in order. A stage only adds; it never
    resets another stage's work."""

    industry: Industry
    policy: IndustryRefreshPolicy
    run_date: date
    # The last published package, or None before the first one.
    previous: IndustryPackage | None = None
    candidates_seen: int = 0
    # The stage running now, for the progress a waiting page shows.
    stage: str = ""
    # Domains step 2 kept for this industry; step 3 sorts the ones not sorted yet.
    candidates: list[str] = field(default_factory=list)
    # Accepted companies of this industry, from step 3.
    companies: list[Company] = field(default_factory=list)
    # For the waiting page only (core/preview.py). Names by domain of companies
    # whose site was read and that are not sorted yet, then the ones step 3
    # accepted, in the order it did.
    being_checked: dict[str, str] = field(default_factory=dict)
    sorted_early: list[PreviewCompany] = field(default_factory=list)
    counts: Counts | None = None
    # Read by step 4a, reused by 4b, so the same rows are never read twice.
    rounds: list[RoundRow] = field(default_factory=list)
    posts: list[PostRow] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    people: list[Person] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)
    summary: str | None = None
    primer: Primer | None = None
    # Domains news and people were read for today (step 4b/4c).
    watched: list[str] = field(default_factory=list)
    removed: Counter[str] = field(default_factory=Counter)
    missing: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    timings: list[dict[str, Any]] = field(default_factory=list)
    # Set by the publish step; the job writes them under the claim check.
    package: IndustryPackage | None = None
    totals: dict[str, int] = field(default_factory=dict)
    publish: bool = False
    hold_reason: str | None = None
