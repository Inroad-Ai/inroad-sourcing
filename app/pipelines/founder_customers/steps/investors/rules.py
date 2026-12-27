"""Turns the model's picks and our own portfolio lists into investors. A news
pick is kept only when its quote is in the result's title or snippet word for
word and names the investor, so the model can't add an investor of its own.
Investors that back more competitors come first. Pure."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Literal

from app.pipelines.founder_customers.schemas.customer_search import (
    FoundCompetitor,
    FoundInvestor,
    InvestorBacking,
)
from app.pipelines.founder_customers.schemas.investors import InvestorPick
from app.pipelines.founder_customers.shared.text import clean_terms
from app.pipelines.founder_customers.steps.investors.results import NewsResult

InvestorKind = Literal["firm", "angel"]
# An investor's name and kind, and one competitor it backs.
Backing = tuple[str, InvestorKind, InvestorBacking]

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


# News about a loan, not a funding round: its investors are lenders.
_DEBT = re.compile(
    r"\b(credit facility|credit line|line of credit|debt financing|debt facility|term loan|"
    r"loan|lenders?|lead arranger|revolving)\b",
    re.IGNORECASE,
)
_EQUITY = re.compile(
    r"\b(seed|pre-seed|series [a-h]|equity|venture|funding round|growth round|investment)\b",
    re.IGNORECASE,
)
# Words that end a firm's name, taken when the news writes them right after it.
_NAME_TAIL = re.compile(
    r"(?:\s*[/&+]\s*[A-Z][\w.'-]*"
    r"|\s+(?:Capital|Ventures?|Partners|Management|Group|Fund|Funds|Investments?|Equity|"
    r"Holdings|VC|Growth|Advisors|Associates))+"
)


def is_loan_news(text: str) -> bool:
    return bool(_DEBT.search(text)) and not _EQUITY.search(text)


def full_name(name: str, text: str) -> str:
    """The name as the news writes it in full: "Turn" in "led by Turn/River
    Capital" becomes "Turn/River Capital". Unchanged when the news has no more."""
    at = text.casefold().find(name.casefold())
    if at < 0:
        return name
    tail = _NAME_TAIL.match(text, at + len(name))
    return text[at : tail.end()] if tail else text[at : at + len(name)]


def backings_from_picks(
    picks: Sequence[InvestorPick], results: Sequence[NewsResult], *, own_name: str
) -> list[Backing]:
    """(name, kind, backing) for each pick its result proves. Loans are dropped."""
    kept: list[Backing] = []
    for pick in picks:
        if not 1 <= pick.result <= len(results):
            continue
        result = results[pick.result - 1]
        text = " ".join(f"{result.title} {result.snippet}".split())
        if pick.money == "debt" or is_loan_news(text):
            continue
        [name] = clean_terms([pick.investor], limit=1, max_chars=_MAX_NAME_CHARS) or [""]
        name = full_name(name, text)[:_MAX_NAME_CHARS] if name else name
        quote = " ".join(pick.quote.split())
        if not name or name.casefold() in _NOT_A_NAME or len(_key(name)) < 2:
            continue
        if _key(name) in {_key(result.competitor.name), _key(own_name)}:
            continue
        if not quote or _flat(quote) not in _flat(f"{result.title} {result.snippet}"):
            continue
        if name.casefold() not in quote.casefold():
            # The quote names it, but cut short: keep it when the news has the rest.
            short = " ".join(pick.investor.split()).casefold()
            if not short or short not in quote.casefold():
                continue
        rounds = clean_terms([pick.round or ""], limit=1, max_chars=_MAX_ROUND_CHARS)
        kept.append(
            (
                name,
                "angel" if pick.kind == "person" else "firm",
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
) -> list[Backing]:
    """`listed` maps a competitor's domain to (investor name, portfolio url).
    Our portfolio lists are firms'."""
    kept: list[Backing] = []
    for competitor in competitors:
        domain = domain_of.get(competitor.website)
        for name, url in listed.get(domain or "", ()):
            kept.append(
                (
                    name,
                    "firm",
                    InvestorBacking(competitor=competitor.name, source="portfolio", url=url),
                )
            )
    return kept


def merge_investors(backings: Sequence[Backing], *, limit: int) -> list[FoundInvestor]:
    """One investor per name, one backing per competitor (a portfolio page
    first, else the first news result), most competitors backed first. Ties
    keep the order given, so pass portfolio backings before news."""
    names: dict[str, str] = {}
    kinds: dict[str, InvestorKind] = {}
    by_key: dict[str, dict[str, InvestorBacking]] = {}
    for name, kind, backing in backings:
        key = _key(name)
        names.setdefault(key, name)
        # A firm anywhere wins: a portfolio list or one result is enough.
        kinds[key] = "firm" if kinds.get(key) == "firm" else kind
        backs = by_key.setdefault(key, {})
        held = backs.get(backing.competitor)
        if held is None or (held.source == "news" and backing.source == "portfolio"):
            backs[backing.competitor] = backing
    order = list(by_key)
    order.sort(key=lambda key: -len(by_key[key]))
    return [
        FoundInvestor(name=names[key], kind=kinds[key], backs=list(by_key[key].values()))
        for key in order[:limit]
    ]
