"""What the competitor stage asks the model for: which numbered search
results are products like the founder's. The website always comes from the
result itself, never from the model."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class CompetitorPick(BaseModel):
    model_config = ConfigDict(extra="ignore")

    result: int
    name: str
    about: str


class CompetitorPicks(BaseModel):
    model_config = ConfigDict(extra="ignore")

    competitors: list[CompetitorPick] = Field(default_factory=list)
