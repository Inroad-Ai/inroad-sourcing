"""What the investor stage asks the model for: which numbered news results
name an investor in a competitor, and the exact words that name it. The link
always comes from the result itself, never from the model."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class InvestorPick(BaseModel):
    model_config = ConfigDict(extra="ignore")

    result: int
    investor: str
    # firm: a fund or company. person: one person investing their own money.
    kind: Literal["firm", "person"] = "firm"
    # equity: a funding round. debt: a loan or credit line, never kept.
    money: Literal["equity", "debt"] = "equity"
    round: str | None = None
    quote: str


class InvestorPicks(BaseModel):
    model_config = ConfigDict(extra="ignore")

    investors: list[InvestorPick] = Field(default_factory=list)
