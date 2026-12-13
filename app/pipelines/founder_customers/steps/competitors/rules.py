"""Turns the model's picks into competitors. Every competitor is a search
result the model pointed to by number: its website is that result's, so the
model can't add a competitor or a link of its own. Pure."""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import urlsplit

from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.schemas.competitors import CompetitorPick
from app.pipelines.founder_customers.schemas.customer_search import FoundCompetitor
from app.pipelines.founder_customers.shared.text import clean_terms
from app.pipelines.founder_customers.steps.competitors.results import ResultSite

_MAX_NAME_CHARS = 80


def _website(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme or 'https'}://{parts.hostname}"


def _about(pick: CompetitorPick, site: ResultSite, policy: CustomerSearchPolicy) -> str:
    [about] = clean_terms([pick.about], limit=1, max_chars=policy.max_about_chars) or [""]
    if about:
        return about
    return site.title[: policy.max_about_chars]


def competitors_from_picks(
    picks: Sequence[CompetitorPick],
    sites: Sequence[ResultSite],
    *,
    own_name: str,
    policy: CustomerSearchPolicy,
) -> list[FoundCompetitor]:
    kept: list[FoundCompetitor] = []
    used: set[str] = set()
    for pick in picks:
        if not 1 <= pick.result <= len(sites):
            continue
        site = sites[pick.result - 1]
        [name] = clean_terms([pick.name], limit=1, max_chars=_MAX_NAME_CHARS) or [""]
        if not name or site.domain in used or name.casefold() == own_name.casefold():
            continue
        used.add(site.domain)
        kept.append(
            FoundCompetitor(name=name, website=_website(site.url), about=_about(pick, site, policy))
        )
        if len(kept) == policy.max_competitors:
            break
    return kept
