"""Funding rounds: what a report of one says, and whether two reports are
the same round (inroad-docs proposals/hiring-intent-2026-11-07.md, 5a).
Pure.

A report's stage and amount come only from its own words ("raises $12M
Series A"); nothing is inferred. Two reports are one round when they are
about the same company, dated within MERGE_WINDOW of each other, and their
amounts agree when both state one."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum

MERGE_WINDOW = timedelta(days=45)
# Two stated amounts are the same round within this share of the larger:
# "$12M" in one report and "$12.5M" in another.
AMOUNT_TOLERANCE = 0.2

_STAGE = re.compile(
    r"\b(pre-?seed|seed|series\s+[a-h]\b(?:\s*extension)?|growth round|bridge round)",
    re.IGNORECASE,
)
# "$12M", "$12.5 million", "$1.2B", "USD 40 million", "€8M" (amount kept
# only in US dollars: another currency is not converted, so not kept).
_AMOUNT = re.compile(
    r"(?:\$|\bUSD\s?)\s?(?P<number>\d{1,4}(?:[.,]\d{1,3})?)\s?"
    r"(?P<unit>k|thousand|m|mm|mn|million|b|bn|billion)\b",
    re.IGNORECASE,
)
_UNITS = {
    "k": 10**3,
    "thousand": 10**3,
    "m": 10**6,
    "mm": 10**6,
    "mn": 10**6,
    "million": 10**6,
    "b": 10**9,
    "bn": 10**9,
    "billion": 10**9,
}
# A raise larger than this is a misread ("$2 trillion market").
_MAX_AMOUNT = 50 * 10**9


class DateBasis(StrEnum):
    """How a round's date is known, best first: a round takes the best of
    its reports'."""

    EVENT_DATE = "event_date"  # the report dates the round itself
    PUBLICATION = "publication"  # when the report was published
    OBSERVED = "observed"  # when we first read the report


@dataclass(frozen=True)
class RoundFacts:
    stage: str | None  # "Series A", "Seed"...
    amount_usd: int | None


def read_round(text: str) -> RoundFacts:
    """The stage and US-dollar amount a report's own words state."""
    stage_match = _STAGE.search(text)
    stage = _stage_label(stage_match.group(1)) if stage_match else None
    amount = None
    amount_match = _AMOUNT.search(text)
    if amount_match:
        number = float(amount_match["number"].replace(",", "."))
        value = int(number * _UNITS[amount_match["unit"].lower()])
        amount = value if 0 < value <= _MAX_AMOUNT else None
    return RoundFacts(stage=stage, amount_usd=amount)


def same_round(
    first_on: date, first_amount: int | None, second_on: date, second_amount: int | None
) -> bool:
    if abs(first_on - second_on) > MERGE_WINDOW:
        return False
    if first_amount is None or second_amount is None:
        return True
    larger = max(first_amount, second_amount)
    return abs(first_amount - second_amount) <= AMOUNT_TOLERANCE * larger


def _stage_label(raw: str) -> str:
    words = re.sub(r"\s+", " ", raw.strip()).lower()
    if words.replace("-", "") == "preseed":
        return "Pre-seed"
    if words.startswith("series"):
        parts = words.split(" ")
        label = f"Series {parts[1].upper()}"
        return f"{label} extension" if "extension" in words else label
    return words.capitalize()
