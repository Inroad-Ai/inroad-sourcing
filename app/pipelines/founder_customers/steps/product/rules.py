"""What code checks after the summary call. A quote counts only when those
words are on a page we read; a value whose quote is not found is left out.
Customer names must appear on the site. Segments and buyer titles are
Introlee's judgement, so they stay without a quote, marked as inferred."""

from __future__ import annotations

import re
from collections.abc import Sequence
from uuid import UUID

from app.domain.extraction import FactType, ValidatedFact
from app.domain.website_crawl import CleanDocument
from app.pipelines.founder_customers.schemas.product_read import (
    ProductSuggestion,
    Sourced,
    SuggestedSegment,
)
from app.pipelines.founder_customers.shared.text import quote_of
from app.pipelines.founder_customers.steps.product.prompt import ProductAnswer, Quoted

MIN_QUOTE_CHARS = 8
MAX_QUOTE_CHARS = 240


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[\u2018\u2019\u201c\u201d]", "'", text)).strip().lower()


class Pages:
    def __init__(self, documents: Sequence[CleanDocument]) -> None:
        self._pages = [
            (d.final_url, _plain(f"{d.title or ''} {d.description or ''} {d.clean_text}"))
            for d in documents
        ]

    def find(self, quote: str) -> str | None:
        wanted = _plain(quote)
        if len(wanted) < MIN_QUOTE_CHARS:
            return None
        return next((url for url, text in self._pages if wanted in text), None)

    def names(self, name: str) -> str | None:
        wanted = _plain(name)
        if len(wanted) < 2:
            return None
        pattern = re.compile(rf"(?<![a-z0-9]){re.escape(wanted)}(?![a-z0-9])")
        return next((url for url, text in self._pages if pattern.search(text)), None)


def _sourced(answer: Quoted | None, pages: Pages) -> Sourced | None:
    if answer is None or not answer.text.strip():
        return None
    url = pages.find(answer.quote)
    if url is None:
        return None
    return Sourced(
        value=answer.text.strip(), quote=quote_of(answer.quote, MAX_QUOTE_CHARS), url=url
    )


def _support(quote: str, pages: Pages) -> dict[str, str]:
    """The quote and page when the words are on the site, else empty: the
    row is then Introlee's own judgement."""
    url = pages.find(quote)
    return (
        {"quote": quote_of(quote, MAX_QUOTE_CHARS), "url": url} if url else {"quote": "", "url": ""}
    )


def _inferred(text: str, quote: str, pages: Pages) -> Sourced:
    return Sourced(value=text.strip(), **_support(quote, pages))


def _all(answers: Sequence[Quoted], pages: Pages) -> list[Sourced]:
    found = (_sourced(a, pages) for a in answers)
    return [s for s in found if s is not None]


def _from_fact(
    facts: Sequence[ValidatedFact], kind: FactType, urls: dict[UUID, str]
) -> Sourced | None:
    for fact in facts:
        value = fact.value.get("text") or fact.value.get("name")
        if fact.fact_type is kind and value and fact.evidence:
            evidence = fact.evidence[0]
            url = urls.get(evidence.source_document_id)
            if url:
                return Sourced(
                    value=value, quote=quote_of(evidence.excerpt, MAX_QUOTE_CHARS), url=url
                )
    return None


def suggest(
    answer: ProductAnswer | None,
    facts: Sequence[ValidatedFact],
    documents: Sequence[CleanDocument],
    urls: dict[UUID, str],
) -> ProductSuggestion:
    """The rows to suggest. Without the summary call, the extractors' checked
    facts still fill the name, description and features."""
    pages = Pages(documents)
    from_facts = ProductSuggestion(
        name=_from_fact(facts, FactType.COMPANY_NAME, urls),
        description=_from_fact(facts, FactType.COMPANY_DESCRIPTION, urls),
        category=_from_fact(facts, FactType.INDUSTRY, urls),
        features=[
            s
            for f in facts
            if f.fact_type is FactType.PRODUCT
            and (s := _from_fact([f], FactType.PRODUCT, urls)) is not None
        ][:8],
    )
    if answer is None:
        return from_facts
    customers = []
    for name in dict.fromkeys(n.strip() for n in answer.customers_named if n.strip()):
        url = pages.names(name)
        if url:
            customers.append(Sourced(value=name, quote=name, url=url))
    return ProductSuggestion(
        name=_sourced(answer.name, pages) or from_facts.name,
        one_liner=_sourced(answer.one_liner, pages),
        description=from_facts.description,
        category=_sourced(answer.category, pages) or from_facts.category,
        kind=answer.kind,
        price=_sourced(answer.price, pages),
        features=_all(answer.features, pages) or from_facts.features,
        works_with=_all(answer.works_with, pages),
        who_pays=[_inferred(a.text, a.quote, pages) for a in answer.who_pays if a.text.strip()],
        strongest_claim=_sourced(answer.strongest_claim, pages),
        customers_named=customers,
        segments=[
            SuggestedSegment(name=s.name.strip(), why=s.why.strip(), **_support(s.quote, pages))
            for s in answer.segments
            if s.name.strip()
        ],
    )
