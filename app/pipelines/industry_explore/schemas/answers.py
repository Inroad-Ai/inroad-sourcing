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
    charge: str | None = Field(
        default=None,
        description="Exact words from its text saying how it charges (a price, "
        "per seat, per patient, a free plan), or null when the text does not say",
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


class DefinedSub(BaseModel):
    slug: str
    name: str


class DefineAnswer(BaseModel):
    # False for words that are not an industry ("hello", a company, a job title).
    is_industry: bool
    # A slug from the known list when the words mean that industry.
    same_as: str | None = None
    name: str | None = None
    blurb: str | None = None
    sub_industries: list[DefinedSub] = Field(default_factory=list)
    hint_words: list[str] = Field(
        default_factory=list, description="Lowercase words a company in it uses about itself"
    )
