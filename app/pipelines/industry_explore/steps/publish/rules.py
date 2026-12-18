"""When a new package goes live by itself, and when a person looks first.
Pure. The first version of an industry always waits for a person; after
that a package is held only when a total drops below half of the last
published one, which means a source broke, not that the industry shrank."""

from __future__ import annotations

from collections.abc import Mapping

FIRST_VERSION = "first_version"


def decide(
    totals: Mapping[str, int],
    previous: Mapping[str, int] | None,
    *,
    hold_below_share: float,
) -> tuple[bool, str | None]:
    """(publish, hold_reason)."""
    if previous is None:
        return False, FIRST_VERSION
    for key, before in previous.items():
        now = totals.get(key, 0)
        if before > 0 and now < before * hold_below_share:
            return False, f"{key}_dropped:{before}->{now}"
    return True, None
