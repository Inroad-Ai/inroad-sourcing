"""What the deciding model answers (step 6): one verdict per customer, all in
one answer. Loose on purpose; steps/research/rules.py decides what counts."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class RuleVerdict(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # The RULE number it was given.
    rule: int
    # "yes" or "no", as the quote shows.
    answer: str = ""
    quote: str = ""


class Verdict(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # The CUSTOMER number it was given.
    number: int
    # The id of the CUSTOMER TYPE this customer is, "none" when it is none of
    # them, empty when the model left it out (then nothing is checked).
    type: str = ""
    # Asked for every customer, so the giants rule is applied by code: "giant",
    # "normal" or "unknown".
    size: str = ""
    # Its staff as the model knows it, 0 when unknown.
    staff: int = 0
    keep: bool
    # Kept: "strong" when the page shows the need or the right kind, else
    # "possible". Removed: one of the reasons in steps/research/rules.py.
    fit: str = ""
    reason: str = ""
    # Kept: one short sentence, and the exact words that show it.
    why: str = ""
    quote: str = ""
    # Kept: the number on the customer's PEOPLE line of the person to write to
    # about this product, 0 when nobody fits.
    person: int = 0
    # Kept: only the founder's rules its own words answer.
    rules: list[RuleVerdict] = Field(default_factory=list)


class Verdicts(BaseModel):
    model_config = ConfigDict(extra="ignore")

    customers: list[Verdict] = Field(default_factory=list)
