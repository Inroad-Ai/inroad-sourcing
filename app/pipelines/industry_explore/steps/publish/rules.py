"""When a new package goes live by itself, and when a person looks first.
Pure. A first version goes live once it has enough companies; after
that a package is held only when a total drops below half of the last
published one, which means a source broke, not that the industry shrank."""

from __future__ import annotations

from collections.abc import Mapping

FIRST_VERSION = "first_version"
TOO_FEW_COMPANIES = "too_few_companies"


def decide(
    totals: Mapping[str, object],
    previous: Mapping[str, object] | None,
    *,
    hold_below_share: float,
    first_version_min_companies: int | None = None,
) -> tuple[bool, str | None]:
    """(publish, hold_reason). With `first_version_min_companies` (an
    industry a person asked for) a first version goes live by itself once it
    has that many companies, and waits for more otherwise."""
    if previous is None:
        if first_version_min_companies is None:
            return False, FIRST_VERSION
        companies = totals.get("companies", 0)
        if isinstance(companies, int) and companies >= first_version_min_companies:
            return True, None
        return False, TOO_FEW_COMPANIES
    # A stored refresh's totals also carry run details (candidates, usage,
    # timings): only the published counts in `totals` are compared.
    for key, now in totals.items():
        before = previous.get(key, 0)
        if not isinstance(before, int) or not isinstance(now, int):
            continue
        if before > 0 and now < before * hold_below_share:
            return False, f"{key}_dropped:{before}->{now}"
    return True, None
