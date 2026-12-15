"""Request quotas for external APIs. Pure.

A QuotaRule is a platform's published allowance (e.g. 1,000 a day, 500 in
total). The ledger (app/db/api_quota.py) counts every request against each
rule of its source for the current period, and a request is made only once
it has been counted; when any rule is used up the run stops, so the
platform's limit is never crossed and no request fails for lack of credit."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

Period = Literal["day", "week", "month", "total"]
PERIODS: tuple[str, ...] = ("day", "week", "month", "total")
_EPOCH = date(1970, 1, 1)


@dataclass(frozen=True)
class QuotaRule:
    limit: int
    period: Period


def period_start(period: Period, today: date) -> date:
    """Where the current window began: UTC day, ISO week (Monday), calendar
    month, or one fixed window for a one-time ('total') allowance."""
    if period == "day":
        return today
    if period == "week":
        return today - timedelta(days=today.weekday())
    if period == "month":
        return today.replace(day=1)
    return _EPOCH
