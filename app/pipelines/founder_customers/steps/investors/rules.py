"""Turns the model's picks and our own portfolio lists into investors. A news
pick is kept only when its quote is in the result's title or snippet word for
word and names the investor, so the model can't add an investor of its own.
Investors that back more competitors come first. Pure."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from app.pipelines.founder_customers.schemas.customer_search import (
    FoundCompetitor,
    FoundInvestor,
    InvestorBacking,
)
from app.pipelines.founder_customers.schemas.investors import InvestorPick
from app.pipelines.founder_customers.shared.text import clean_terms
from app.pipelines.founder_customers.steps.investors.results import NewsResult

_MAX_NAME_CHARS = 80
_MAX_ROUND_CHARS = 40
# Words a model may return that name no one.
_NOT_A_NAME = {
    "investors",
    "investor",
    "angel investors",
    "angels",
    "existing investors",
    "new investors",
    "undisclosed",
    "undisclosed investors",
    "others",
    "various",
}


def _flat(text: str) -> str:
    return " ".join(text.split()).casefold()


def _key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.casefold())


def backings_from_picks(
    picks: Sequence[InvestorPick], results: Sequence[NewsResult], *, own_name: str
) -> list[tuple[str, InvestorBacking]]:
    kept: list[tuple[str, InvestorBacking]] = []
    for pick in picks:
        if not 1 <= pick.result <= len(results):
            continue
        result = results[pick.result - 1]
        [name] = clean_terms([pick.investor], limit=1, max_chars=_MAX_NAME_CHARS) or [""]
        quote = " ".join(pick.quote.split())
        if not name or name.casefold() in _NOT_A_NAME or len(_key(name)) < 2:
            continue
        if _key(name) in {_key(result.competitor.name), _key(own_name)}:
            continue
        if not quote or _flat(quote) not in _flat(f"{result.title} {result.snippet}"):
            continue
        if name.casefold() not in quote.casefold():
            continue
        rounds = clean_terms([pick.round or ""], limit=1, max_chars=_MAX_ROUND_CHARS)
        kept.append(
            (
                name,
                InvestorBacking(
                    competitor=result.competitor.name,
                    round=rounds[0] if rounds else None,
                    source="news",
                    url=result.url,
                    quote=quote,
                ),
            )
        )
    return kept


def backings_from_portfolios(
    competitors: Sequence[FoundCompetitor],
    listed: Mapping[str, Sequence[tuple[str, str]]],
    domain_of: Mapping[str, str],
) -> list[tuple[str, InvestorBacking]]:
    """`listed` maps a competitor's domain to (investor name, portfolio url)."""
    kept: list[tuple[str, InvestorBacking]] = []
    for competitor in competitors:
        domain = domain_of.get(competitor.website)
        for name, url in listed.get(domain or "", ()):
            kept.append(
                (name, InvestorBacking(competitor=competitor.name, source="portfolio", url=url))
            )
    return kept


def merge_investors(
    backings: Sequence[tuple[str, InvestorBacking]], *, limit: int
) -> list[FoundInvestor]:
    """One investor per name, one backing per competitor (a portfolio page
    first, else the first news result), most competitors backed first. Ties
    keep the order given, so pass portfolio backings before news."""
    names: dict[str, str] = {}
    by_key: dict[str, dict[str, InvestorBacking]] = {}
    for name, backing in backings:
        key = _key(name)
        names.setdefault(key, name)
        backs = by_key.setdefault(key, {})
        held = backs.get(backing.competitor)
        if held is None or (held.source == "news" and backing.source == "portfolio"):
            backs[backing.competitor] = backing
    order = list(by_key)
    order.sort(key=lambda key: -len(by_key[key]))
    return [
        FoundInvestor(name=names[key], backs=list(by_key[key].values())) for key in order[:limit]
    ]
