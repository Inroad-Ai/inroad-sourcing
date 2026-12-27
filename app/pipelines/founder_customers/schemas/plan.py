"""The search plan: the shape the model fills in, and what later stages
read. Loose on purpose: the model's answer is parsed here, then every rule
(limits, allowed categories, the right field for each kind) is applied in
steps/plan/rules.py, so one bad item never sinks the plan."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class TypePlan(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    # company: each list is read by the sources that hold that kind of text.
    # Short phrases a company writes when it has the need (job posts, HN).
    need_phrases: list[str] = Field(default_factory=list)
    # What kind of company the customer is (YC and BetaList descriptions).
    company_words: list[str] = Field(default_factory=list)
    # Job titles hired when the need is there (company discovery).
    hiring_roles: list[str] = Field(default_factory=list)
    # Technology names (GitHub); empty when the product isn't technical.
    tech_terms: list[str] = Field(default_factory=list)
    # Overture category ids (steps/plan/place_categories.py): for a place, and for
    # a company that is a customer because of its trade (accountants, schools).
    place_categories: list[str] = Field(default_factory=list)
    # company, community or person: full web search sentences.
    web_queries: list[str] = Field(default_factory=list)
    # Job titles of who buys at this kind of customer, read by the research step.
    buyer_titles: list[str] = Field(default_factory=list)


class SearchChoice(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    use: bool = True
    # One short sentence, shown to the founder and kept for the run's notes.
    why: str = ""


class SearchPlan(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # Which of the seven searches fit this product (core/searches.py). Empty
    # only for a plan nobody made through steps/plan/rules.py.
    searches: list[SearchChoice] = Field(default_factory=list)
    competitor_queries: list[str] = Field(default_factory=list)
    customer_types: list[TypePlan] = Field(default_factory=list)
    # Where to look on the map when the founder named a country and no city.
    cities: list[str] = Field(default_factory=list)
    # "model" when the model wrote it, "fallback" when it was built from the
    # founder's own words because the model was unavailable.
    source: Literal["model", "fallback"] = "model"

    def is_on(self, name: str) -> bool:
        """Whether a search may run. A plan with no choices recorded leaves
        every search on."""
        if not self.searches:
            return True
        return any(choice.name == name and choice.use for choice in self.searches)
