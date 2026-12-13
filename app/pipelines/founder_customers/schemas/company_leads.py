"""What the lead-reading model answers: companies named in web results
or on competitors' customer pages. Loose on purpose; the rules in
steps/companies/rules.py decide what is kept."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class LeadPick(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    type: str
    result: int | None = None
    page: int | None = None
    # The result is this company's own website.
    own_site: bool = False


class LeadPicks(BaseModel):
    model_config = ConfigDict(extra="ignore")

    companies: list[LeadPick] = Field(default_factory=list)
