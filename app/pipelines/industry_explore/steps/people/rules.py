"""Which listed people Explore shows, and the line that says why. Pure.
Founders and leaders only; never a contact channel: Explore is for
learning, not for reaching out."""

from __future__ import annotations

from typing import Literal

from app.schemas.company_people import PersonView

FOUNDER = "founder"
LEADER_SENIORITY = frozenset({"c_level", "vp", "head_or_director"})
LEADER_FUNCTIONS = frozenset({"executive", "engineering", "product", "data", "security"})


def pick(person: PersonView) -> tuple[Literal["founder", "leader"], str, str | None] | None:
    """(kind, role title, the page that names them) for a founder or a
    leader, else None."""
    best: tuple[int, Literal["founder", "leader"], str, str | None] | None = None
    for affiliation in person.affiliations:
        if affiliation.kind != "staff":
            continue
        for role in affiliation.roles:
            url = role.evidence[0].page_url if role.evidence else None
            kind: Literal["founder", "leader"]
            if role.seniority == FOUNDER:
                rank, kind = 0, "founder"
            elif role.seniority in LEADER_SENIORITY and role.function in LEADER_FUNCTIONS:
                rank, kind = 1, "leader"
            else:
                continue
            if best is None or rank < best[0]:
                best = (rank, kind, role.title, url)
    return None if best is None else best[1:]


def why(kind: str, role: str, company: str, problem: str | None) -> str:
    lead = f"{role} at {company}" if kind == "leader" else f"Founded {company} ({role})"
    return f"{lead}, working on: {problem}" if problem else lead


def investor_why(count: int, names: list[str], industry: str) -> str:
    """From its own portfolio page: what it backs here, never an amount."""
    shown = ", ".join(names)
    more = f" and {count - len(names)} more" if count > len(names) else ""
    companies = "company" if count == 1 else "companies"
    return f"Its portfolio page lists {count} {industry.lower()} {companies}: {shown}{more}"
