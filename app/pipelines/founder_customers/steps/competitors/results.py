"""Web search results that could name a competitor: one per website, never a
site that is no product's own (social, forums, job boards, review and blog
hosts), ranked by how many of the plan's searches found it. Pure."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.discovery.scope_policy import registrable_domain
from app.domain.olostep import SearchHit
from app.pipelines.founder_customers.shared.site_lists import NOT_COMPETITOR_DOMAINS


@dataclass(frozen=True)
class ResultSite:
    """One website from the searches: its first result, and how many of the
    searches returned it."""

    domain: str
    url: str
    title: str
    snippet: str
    found_by: int


def site_domain(url: str) -> str | None:
    host = (urlsplit(url).hostname or "").lower()
    return registrable_domain(host) if host else None


def rank_sites(
    hit_lists: Sequence[Sequence[SearchHit]],
    *,
    own_domain: str | None,
    limit: int,
    known: Collection[str] = (),
) -> list[ResultSite]:
    """`known` are the websites of competitors the founder already has."""
    first: dict[str, SearchHit] = {}
    found_by: dict[str, int] = {}
    order: list[str] = []
    for hits in hit_lists:
        seen_here: set[str] = set()
        for hit in hits:
            domain = site_domain(hit.url)
            if not domain or domain in NOT_COMPETITOR_DOMAINS or domain == own_domain:
                continue
            if domain in known:
                continue
            if domain not in first:
                first[domain] = hit
                order.append(domain)
            if domain not in seen_here:
                found_by[domain] = found_by.get(domain, 0) + 1
                seen_here.add(domain)
    ranked = sorted(order, key=lambda d: -found_by[d])[:limit]
    return [
        ResultSite(
            domain=d,
            url=first[d].url,
            title=" ".join((first[d].title or "").split()),
            snippet=" ".join((first[d].description or "").split()),
            found_by=found_by[d],
        )
        for d in ranked
    ]
