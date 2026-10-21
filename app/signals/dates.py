"""Publication-date parsing for feeds and article metadata. Returns an aware
UTC datetime or None - never a guess. An unparseable or implausible date is
dropped (the item is then undated), not repaired."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

from app.domain.signals import plausible_published_at

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Values longer than this are not dates; refuse before parsing anything.
_MAX_DATE_CHARS = 64


def parse_datetime(raw: str | None) -> datetime | None:
    """ISO 8601 (with or without time, 'Z' or offset) or RFC 822. A value
    with a time but no zone is read as UTC; a date-only value as midnight
    UTC. Both only matter to day precision downstream."""
    if not raw:
        return None
    value = raw.strip()
    if not value or len(value) > _MAX_DATE_CHARS:
        return None
    parsed = _iso(value) or _rfc822(value)
    if parsed is None:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def plausible(
    value: datetime | None, *, observed_at: datetime, skew: timedelta = timedelta(days=1)
) -> datetime | None:
    if value is None:
        return None
    return (
        value
        if plausible_published_at(value, observed_at=observed_at, max_future_skew=skew)
        else None
    )


def _iso(value: str) -> datetime | None:
    candidate = value.replace("Z", "+00:00").replace("z", "+00:00")
    if _DATE_ONLY.match(candidate):
        candidate += "T00:00:00"
    try:
        return datetime.fromisoformat(candidate)
    except ValueError:
        return None


def _rfc822(value: str) -> datetime | None:
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
