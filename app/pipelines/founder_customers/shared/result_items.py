"""Runs (customer type, query) web searches together and numbers the results
the way the reading models are given them."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass

from app.pipelines.founder_customers.shared.text import domain_of
from app.pipelines.founder_customers.shared.web_search import WebSearch


@dataclass(frozen=True)
class ResultItem:
    number: int
    type_id: str
    query: str
    domain: str
    url: str
    title: str
    snippet: str


def round_robin(lists: Sequence[tuple[str, list[str]]], limit: int) -> list[tuple[str, str]]:
    """(type id, query), each type's first query first, then each second."""
    picked: list[tuple[str, str]] = []
    for i in range(max((len(q) for _, q in lists), default=0)):
        for type_id, queries in lists:
            if i < len(queries):
                picked.append((type_id, queries[i]))
    return picked[:limit]


async def search_items(search: WebSearch, queries: Sequence[tuple[str, str]]) -> list[ResultItem]:
    """One item per URL, interleaved across queries so every type's results
    reach the model."""
    hit_lists = await asyncio.gather(*(search.search(q) for _, q in queries))
    items: list[ResultItem] = []
    seen: set[str] = set()
    for i in range(max((len(h) for h in hit_lists), default=0)):
        for (type_id, query), hits in zip(queries, hit_lists, strict=True):
            if i >= len(hits) or hits[i].url in seen:
                continue
            hit = hits[i]
            seen.add(hit.url)
            items.append(
                ResultItem(
                    number=len(items) + 1,
                    type_id=type_id,
                    query=query,
                    domain=domain_of(hit.url) or "",
                    url=hit.url,
                    title=(hit.title or "").strip(),
                    snippet=" ".join((hit.description or "").split()),
                )
            )
    return items
