"""Finds ATS board references among the links of pages the crawl already
fetched. Pure: it only reads HTML it is handed and never fetches anything -
a link is evidence of a board token, not a URL to follow.

Which pages may name a company's board. A board link becomes an association
between the researched domain and that board, and ingests the board's jobs
under it, so a link on the wrong kind of page could attribute a third
party's jobs to the company. The policy is deliberately narrow:

- CAREERS / JOBS / JOB pages: `careers_page_link`, the strongest claim.
- the HOME page: `site_link`, weaker (a footer "We're hiring" link is common,
  a link to someone else's board is not).
- every other page type (about, blog, customers, news, press, product, docs,
  ...) is ignored: those pages routinely link to partners, customers and
  portfolio companies, and the company's own board is linked from its home
  or careers page anyway.

The page type is the URL-derived classification of the fetched page, so it
is a heuristic, not proof (`/blog/careers-advice` classifies as careers).
Provenance is kept on the result either way: the source and the page the
link was found on are stored with the association, so a consumer can weigh
or audit it."""

from __future__ import annotations

from collections.abc import Iterable

from app.ats.detector import detect_board
from app.discovery.homepage_parser import extract_links
from app.domain.job_board import (
    BoardDiscoverySource,
    BoardRef,
    DiscoveredBoard,
    board_priority_key,
)
from app.domain.website_crawl import FetchedDocument
from app.domain.website_discovery import PageType

_SOURCE_BY_PAGE_TYPE: dict[PageType, BoardDiscoverySource] = {
    PageType.CAREERS: BoardDiscoverySource.CAREERS_PAGE_LINK,
    PageType.JOBS: BoardDiscoverySource.CAREERS_PAGE_LINK,
    PageType.JOB: BoardDiscoverySource.CAREERS_PAGE_LINK,
    PageType.HOME: BoardDiscoverySource.SITE_LINK,
}


def boards_from_documents(documents: Iterable[FetchedDocument]) -> list[DiscoveredBoard]:
    """One DiscoveredBoard per distinct board, keeping its strongest source
    (a link on a careers/jobs page beats one on the home page).
    Deterministically ordered by `board_priority_key`."""
    best: dict[BoardRef, DiscoveredBoard] = {}
    for document in documents:
        if document.content_type is None or "html" not in document.content_type:
            continue
        source = _SOURCE_BY_PAGE_TYPE.get(document.page_type)
        if source is None:
            continue
        html = document.raw_body.decode("utf-8", errors="replace")
        for link in extract_links(html, document.final_url):
            ref = detect_board(link.url)
            if ref is None:
                continue
            current = best.get(ref)
            if current is None or source.rank > current.source.rank:
                best[ref] = DiscoveredBoard(
                    ref=ref, source=source, discovered_from_url=document.final_url
                )
    return sorted(best.values(), key=board_priority_key)
