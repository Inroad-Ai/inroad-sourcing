"""The funding news results the model reads: one search per competitor, a
few results each, numbered together so a pick names its competitor too.
Pure."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import zip_longest

from app.domain.olostep import SearchHit
from app.pipelines.founder_customers.schemas.customer_search import FoundCompetitor
from app.pipelines.founder_customers.steps.competitors.results import site_domain


@dataclass(frozen=True)
class NewsResult:
    competitor: FoundCompetitor
    url: str
    title: str
    snippet: str


def news_query(competitor: FoundCompetitor) -> str:
    domain = site_domain(competitor.website) or ""
    return f"{competitor.name} {domain} raises funding round led by".strip()


def _flat(text: str | None) -> str:
    return " ".join((text or "").split())


def news_results(
    competitors: Sequence[FoundCompetitor],
    hit_lists: Sequence[Sequence[SearchHit]],
    *,
    per_competitor: int,
    snippet_chars: int,
) -> list[NewsResult]:
    """Results that mention the competitor by name or link to its site, at
    most `per_competitor` each, the same page never twice. Taken in turns
    (every competitor's first result, then every second one), so a cut made
    to fit the model's input drops the weakest results, not whole competitors."""
    kept_lists: list[list[NewsResult]] = []
    seen: set[str] = set()
    for competitor, hits in zip(competitors, hit_lists, strict=True):
        results: list[NewsResult] = []
        name = competitor.name.casefold()
        own = site_domain(competitor.website)
        kept = 0
        for hit in hits:
            title, snippet = _flat(hit.title), _flat(hit.description)[:snippet_chars]
            about_it = name in f"{title} {snippet}".casefold() or (
                own is not None and site_domain(hit.url) == own
            )
            if not about_it or hit.url in seen:
                continue
            seen.add(hit.url)
            results.append(NewsResult(competitor, hit.url, title, snippet))
            kept += 1
            if kept == per_competitor:
                break
        kept_lists.append(results)
    return [r for turn in zip_longest(*kept_lists) for r in turn if r is not None]
