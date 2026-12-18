"""The search plan (AI 1's answer, or inroad-api's copy for a wider round).
Lists are unbounded here on purpose: code trims them (steps/plan/rules.py),
so a long answer is cut instead of refused."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

PERSON_KINDS = (
    "founder",
    "product_design_marketing",
    "developer",
    "researcher",
    "recruiter",
    "investor",
    "community",
    "other",
)


class SearchPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Free strings for the model; check_plan keeps only PERSON_KINDS.
    kinds: list[str] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)
    role_synonyms: list[str] = Field(default_factory=list)
    topics: list[str] = Field(default_factory=list)
    # Narrow to wide: a city, then its country, then a region.
    places: list[str] = Field(default_factory=list)
    queries: list[str] = Field(default_factory=list)
    too_vague: bool = False
    # Short questions for the user when too few people are found.
    widen_prompts: list[str] = Field(default_factory=list)
