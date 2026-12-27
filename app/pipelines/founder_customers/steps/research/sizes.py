"""The staff size a customer type states in its own words ("Software houses
with 50+ staff"), so step 6 can hold a customer to it. Pure.

Only plain size phrases count: a number next to a word for people. Anything
else means the type states no size, and nobody is removed for size."""

from __future__ import annotations

import re
from dataclasses import dataclass

_NUMBER = r"(\d[\d,]*)"
_PEOPLE = r"\s*(?:full[- ]time\s+)?(?:staff|employees|people|engineers|developers|workers)\b"
_AT_LEAST = re.compile(
    rf"\b(?:more than|over|at least|above|minimum(?: of)?)\s+{_NUMBER}{_PEOPLE}", re.I
)
_PLUS = re.compile(rf"\b{_NUMBER}\s*\+{_PEOPLE}", re.I)
_AT_MOST = re.compile(
    rf"\b(?:fewer than|less than|under|below|up to|at most|maximum(?: of)?)\s+{_NUMBER}{_PEOPLE}",
    re.I,
)
_BETWEEN = re.compile(rf"\b{_NUMBER}\s*(?:-|–|to)\s*{_NUMBER}{_PEOPLE}", re.I)


@dataclass(frozen=True)
class StaffSize:
    """The fewest and most staff a type allows; None is no limit."""

    least: int | None = None
    most: int | None = None

    def allows(self, staff: int) -> bool:
        """Whether a known staff count fits. 0 is unknown and always fits:
        missing data is never a reason to remove."""
        if staff <= 0:
            return True
        too_few = self.least is not None and staff < self.least
        too_many = self.most is not None and staff > self.most
        return not (too_few or too_many)


def _int(text: str) -> int:
    return int(text.replace(",", ""))


def staff_size(text: str) -> StaffSize:
    """The size `text` states, or no limit. "Between" wins, then "at least"
    and "at most" together."""
    if match := _BETWEEN.search(text):
        low, high = sorted((_int(match[1]), _int(match[2])))
        return StaffSize(low, high)
    least = _AT_LEAST.search(text) or _PLUS.search(text)
    most = _AT_MOST.search(text)
    return StaffSize(_int(least[1]) if least else None, _int(most[1]) if most else None)
