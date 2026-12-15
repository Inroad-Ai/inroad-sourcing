"""What the group-reading model answers: communities and people named by
web results. Loose on purpose; steps/groups/rules.py
decides what is kept."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class GroupPick(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    type: str
    result: int
    # False when the result only names it: an article, a list, a directory.
    own_page: bool = False
    # Copied from the result's title or snippet.
    quote: str = ""


class GroupPicks(BaseModel):
    model_config = ConfigDict(extra="ignore")

    groups: list[GroupPick] = Field(default_factory=list)
