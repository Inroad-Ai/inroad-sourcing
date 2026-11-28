"""Types shared by the company-register discovery sources. Pure."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class RegisterSource(StrEnum):
    SEC_EDGAR = "sec_edgar"
    IRELAND_CRO = "ireland_cro"
    SINGAPORE_ACRA = "singapore_acra"
    CANADA_CORPORATIONS = "canada_corporations"
    BLUESKY = "bluesky"
    UK_COMPANIES_HOUSE = "uk_companies_house"
    GITHUB_ORG = "github_org"


@dataclass(frozen=True)
class RegisterEntry:
    """One raw lead: a company named by a public register."""

    source: str
    external_id: str
    company_name: str
    country: str
    region: str | None = None
    industry_hint: str | None = None
    raw_data: dict[str, Any] = field(default_factory=dict)


# Registers carry no industry field, so a name word is only a cheap first
# filter. Whole words match exactly; the stems match as word prefixes.
_TECH_WORDS = frozenset({"ai", "data", "labs", "systems", "tech", "saas"})
_TECH_STEMS = ("software", "technolog", "digital", "cloud", "cyber", "robot", "analytic", "fintech")


def looks_like_tech(name: str) -> bool:
    words = [w.strip(".,&()'\"").lower() for w in name.replace("-", " ").split()]
    return any(w in _TECH_WORDS or w.startswith(_TECH_STEMS) for w in words)
