"""Pure helpers that turn register leads and funding rounds into the facts a
company card shows: when it started, how big its team is, where it is, and its
latest money. No database and no network: the callers in db/ read the rows and
pass them here.

Every fact is null when no source carries it. A value is never guessed, so the
page can say "not known yet" instead of a wrong number."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from app.pipelines.industry_explore.schemas.package import LatestFunding

# The earliest founding year we treat as real. Older values in register data
# are placeholders or parsing errors, not a company a person can reach today.
_MIN_YEAR = 1900


def parse_year(value: Any, *, this_year: int) -> int | None:
    """A four-digit year from a register value that may be an int or a string
    like "2020". None when it is missing, not a number, or not a real year.
    A future year is dropped: it cannot be a founding year."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        year = value
    elif isinstance(value, str) and value.strip().isdigit():
        year = int(value.strip())
    else:
        return None
    return year if _MIN_YEAR <= year <= this_year else None


def year_of(data: dict[str, Any], *, this_year: int) -> int | None:
    """The founding year, from `founded_year` first, then the year part of a
    `founded_on` date such as "2021-05-10"."""
    year = parse_year(data.get("founded_year"), this_year=this_year)
    if year is not None:
        return year
    on = data.get("founded_on")
    if isinstance(on, str) and len(on) >= 4 and on[:4].isdigit():
        return parse_year(on[:4], this_year=this_year)
    return None


def parse_team_size(value: Any) -> int | None:
    """A positive head count. None for missing, zero, or anything unparseable:
    a stored 0 means "not recorded", not a company with no people."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        size = value
    elif isinstance(value, str) and value.strip().isdigit():
        size = int(value.strip())
    else:
        return None
    return size if size > 0 else None


@dataclass(frozen=True)
class RawLead:
    """One register row for a domain: its raw_data and the country the register
    recorded (often empty). Rows reach company_facts newest first."""

    raw_data: dict[str, Any]
    country: str | None


@dataclass(frozen=True)
class CompanyFacts:
    founded_year: int | None = None
    team_size: int | None = None
    country: str | None = None


def company_facts(rows: Sequence[RawLead], *, this_year: int) -> CompanyFacts:
    """The first non-null value for each fact, reading rows newest first, so a
    live source wins over the older company file. A country of only whitespace
    counts as missing."""
    year: int | None = None
    team: int | None = None
    country: str | None = None
    for row in rows:
        data = row.raw_data or {}
        if year is None:
            year = year_of(data, this_year=this_year)
        if team is None:
            team = parse_team_size(data.get("team_size"))
        if country is None:
            country = (row.country or "").strip() or None
    return CompanyFacts(founded_year=year, team_size=team, country=country)


@dataclass(frozen=True)
class RoundFact:
    """One public funding round, stripped to what the card needs."""

    announced_on: date
    amount_usd: int | None
    stage: str | None


def latest_funding(rounds: Sequence[RoundFact]) -> LatestFunding | None:
    """The newest round, and whether it is the company's first. None when the
    company has no public round. Rounds arrive newest first, so the first is
    the latest and a single round is the company's first money."""
    if not rounds:
        return None
    newest = rounds[0]
    return LatestFunding(
        amount_usd=newest.amount_usd,
        announced_on=newest.announced_on,
        stage=newest.stage,
        is_first=len(rounds) == 1,
    )
