"""Pure rules for "What is moving": which companies are read today, and how
an event is built, dated and keyed. The date is when it happened, never when
we found it, and the key is stable so the same event is shown once."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from app.pipelines.industry_explore.schemas.package import Company


def watch_list(
    companies: Sequence[Company], *, run_date: date, active: int, rotation: int
) -> list[str]:
    """The `active` busiest companies every day, then `rotation` of the rest
    in turns by day, so no company is left out for long."""
    ranked = sorted(
        companies,
        key=lambda c: (-(c.funding_rounds_12m + c.hiring_posts_90d), c.domain),
    )
    busy = [c.domain for c in ranked[:active] if c.funding_rounds_12m + c.hiring_posts_90d > 0]
    rest = sorted(c.domain for c in companies if c.domain not in set(busy))
    if not rest or rotation <= 0:
        return busy
    start = (run_date.toordinal() * rotation) % len(rest)
    turn = (rest[start:] + rest[:start])[:rotation]
    return busy + turn


SIGNAL_KINDS = {
    "funding": "funding",
    "product_launch": "launch",
    "hiring_announcement": "hiring",
}


def money(amount_usd: int | None) -> str:
    if not amount_usd:
        return ""
    if amount_usd >= 1_000_000:
        return f" of ${amount_usd / 1_000_000:.1f}M".replace(".0M", "M")
    return f" of ${amount_usd:,}"
