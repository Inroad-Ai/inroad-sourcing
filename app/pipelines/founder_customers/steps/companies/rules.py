"""The web results and customer pages the lead-reading model is given, and
how its picks become leads. Every kept name is written in what the model was
given; a website comes only from a result that is the company's own site."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from app.pipelines.founder_customers.schemas.company_leads import LeadPick
from app.pipelines.founder_customers.shared.result_items import ResultItem
from app.pipelines.founder_customers.shared.site_lists import NOT_COMPETITOR_DOMAINS
from app.pipelines.founder_customers.shared.text import MAX_NAME_CHARS, domain_of, quote_of
from app.pipelines.founder_customers.steps.companies.leads import (
    COMPETITOR_CUSTOMERS,
    CUSTOMER_OF,
    NAMED,
    WEB_SEARCH,
    Lead,
    LeadProof,
)


@dataclass(frozen=True)
class PageItem:
    number: int
    competitor: str
    url: str
    names: tuple[str, ...]


def _named_in(name: str, text: str) -> bool:
    return name.casefold() in text.casefold()


def leads_from_picks(
    picks: Sequence[LeadPick],
    *,
    results: Sequence[ResultItem],
    pages: Sequence[PageItem],
    type_ids: set[str],
    max_quote_chars: int,
) -> list[Lead]:
    by_result = {r.number: r for r in results}
    by_page = {p.number: p for p in pages}
    leads: list[Lead] = []
    for pick in picks:
        name = " ".join(pick.name.split())
        if not name or len(name) > MAX_NAME_CHARS or pick.type not in type_ids:
            continue
        if pick.result is not None and pick.result in by_result:
            item = by_result[pick.result]
            if not _named_in(name, f"{item.title} {item.snippet}"):
                continue  # a name the result doesn't have
            domain = domain_of(item.url) if pick.own_site else None
            if domain in NOT_COMPETITOR_DOMAINS:
                domain = None
            quote = item.title if _named_in(name, item.title) else item.snippet
            leads.append(
                Lead(
                    WEB_SEARCH,
                    pick.type,
                    name,
                    domain,
                    item.query,
                    NAMED,
                    LeadProof(quote_of(quote, max_quote_chars), item.url),
                )
            )
        elif pick.page is not None and pick.page in by_page:
            page = by_page[pick.page]
            listed = next((n for n in page.names if n.casefold() == name.casefold()), None)
            if listed is None:
                continue  # not a name the page lists
            leads.append(
                Lead(
                    COMPETITOR_CUSTOMERS,
                    pick.type,
                    listed,
                    None,
                    page.competitor,
                    CUSTOMER_OF,
                    LeadProof(quote=listed, url=page.url),
                )
            )
    return leads
