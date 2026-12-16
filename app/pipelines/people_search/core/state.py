from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from app.pipelines.people_search.schemas.plan import SearchPlan
from app.pipelines.people_search.schemas.search import (
    FoundCompany,
    FoundPerson,
    PeopleSearchBrief,
    SourceKind,
)


@dataclass(frozen=True)
class Hit:
    """One web search result, sorted by code into a kind."""

    url: str
    host: str
    title: str
    snippet: str
    kind: SourceKind


@dataclass
class SearchState:
    """What the stages read and add to, in order."""

    brief: PeopleSearchBrief
    plan: SearchPlan | None = None
    # The place this round searches, and the roles a title must match.
    place: str | None = None
    roles: list[str] = field(default_factory=list)
    hits: list[Hit] = field(default_factory=list)
    companies: list[FoundCompany] = field(default_factory=list)
    people: list[FoundPerson] = field(default_factory=list)
    removed: Counter[str] = field(default_factory=Counter)
    notes: list[str] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    timings: list[dict[str, Any]] = field(default_factory=list)
    needs_detail: bool = False

    @property
    def stopped(self) -> bool:
        return self.needs_detail
