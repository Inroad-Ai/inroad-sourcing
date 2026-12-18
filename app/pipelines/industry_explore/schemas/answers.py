"""What each model call must answer. Code checks every answer afterwards
(rules.py of each step); these only fix the shape."""

from __future__ import annotations

from pydantic import BaseModel, Field


class SortLabel(BaseModel):
    number: int
    # A slug from the list given, or null when the company is in none.
    industry: str | None = None
    sub_industry: str | None = None
    problem: str | None = Field(default=None, description="The problem it solves, plain words")
    one_line: str | None = Field(default=None, description="What it does, one line")
    quote: str | None = Field(
        default=None, description="Exact words copied from its text that prove the industry"
    )


class SortAnswer(BaseModel):
    labels: list[SortLabel]


class ApproachGroup(BaseModel):
    name: str
    numbers: list[int]


class ProblemGroup(BaseModel):
    # The slug of an existing problem this joins, or null for a new one.
    existing_slug: str | None = None
    title: str
    summary: str
    approaches: list[ApproachGroup]


class ProblemsAnswer(BaseModel):
    problems: list[ProblemGroup]
    unclear: list[int] = Field(default_factory=list)
    summary: str | None = Field(default=None, description="One paragraph about the industry")


class PrimerSentenceAnswer(BaseModel):
    text: str
    sources: list[int]


class PrimerSectionAnswer(BaseModel):
    heading: str
    sentences: list[PrimerSentenceAnswer]


class PrimerAnswer(BaseModel):
    sections: list[PrimerSectionAnswer]
