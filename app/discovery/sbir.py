"""SBIR/STTR awards API (US government grants to small tech companies).
Pure: builds the URL and parses the JSON body; nothing is fetched here."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from urllib.parse import urlencode

from app.domain.register_discovery import company_host

SBIR_HOST = "api.www.sbir.gov"
AWARDS_URL = f"https://{SBIR_HOST}/public/api/awards"
PAGE_ROWS = 100

TECH_KEYWORDS = (
    "artificial intelligence",
    "machine learning",
    "software",
    "SaaS",
    "cybersecurity",
    "robotics",
    "data analytics",
)

# Phase III is commercialisation, too late-stage for a new lead.
_PHASES = frozenset({"phase i", "phase ii"})
_ABSTRACT_CHARS = 2000
_NUMBER = re.compile(r"[^\d.]")


class SbirParseError(Exception):
    pass


@dataclass(frozen=True)
class SbirAward:
    award_id: str
    firm: str
    domain: str | None
    state: str | None
    agency: str
    phase: str
    amount: float | None
    title: str | None
    abstract: str | None
    pi_name: str | None
    employees: int | None
    company_url: str | None
    award_date: date | None
    award_year: int | None


def build_url(keyword: str, year: int, start: int = 0) -> str:
    params = {"keyword": keyword, "year": year, "rows": PAGE_ROWS, "start": start}
    return f"{AWARDS_URL}?{urlencode(params)}"


def parse_awards(body: bytes) -> list[SbirAward]:
    """Phase I and II awards with a firm and an id; anything else is skipped."""
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise SbirParseError("unexpected SBIR body") from exc
    if isinstance(data, dict):
        data = data.get("results", data.get("awards"))
    if not isinstance(data, list):
        raise SbirParseError("unexpected SBIR body")
    out: list[SbirAward] = []
    for item in data:
        award = _award(item) if isinstance(item, dict) else None
        if award is not None:
            out.append(award)
    return out


def _award(item: dict[str, Any]) -> SbirAward | None:
    firm = _text(item.get("firm"))
    agency = _text(item.get("agency"))
    ref = _text(item.get("contract")) or _text(item.get("agency_tracking_number"))
    phase = _text(item.get("phase"))
    if not (firm and agency and ref and phase) or phase.lower() not in _PHASES:
        return None
    url = _text(item.get("company_url"))
    abstract = _text(item.get("abstract"))
    return SbirAward(
        award_id=f"{agency}:{ref}",
        firm=firm,
        domain=_domain(url),
        state=_text(item.get("state")),
        agency=agency,
        phase=phase,
        amount=_number(item.get("award_amount")),
        title=_text(item.get("award_title")),
        abstract=abstract[:_ABSTRACT_CHARS] if abstract else None,
        pi_name=_text(item.get("pi_name")),
        employees=_whole(item.get("number_employees")),
        company_url=url,
        award_date=_date(item.get("proposal_award_date")),
        award_year=_whole(item.get("award_year")),
    )


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _domain(url: str | None) -> str | None:
    if not url:
        return None
    return company_host(url if "://" in url else f"https://{url}")


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        try:
            return float(_NUMBER.sub("", value))
        except ValueError:
            return None
    return None


def _whole(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None else None


def _date(value: Any) -> date | None:
    text = _text(value)
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None
