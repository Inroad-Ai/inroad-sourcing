"""Types for the ready-made Discover queries. Pure."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class QueryCategory(StrEnum):
    INDUSTRY_LOCATION = "industry_location"
    SIGNAL = "signal"
    ROLE = "role"
    VISA_SPONSOR = "visa_sponsor"


@dataclass(frozen=True)
class DomainQuery:
    """A named search the frontend shows as a card. Sourcing never runs it."""

    slug: str
    label: str
    category: QueryCategory
    filters: dict[str, str | int] = field(default_factory=dict)
