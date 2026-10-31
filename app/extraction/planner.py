"""ExtractionPlanner: deterministic document selection, chunking, and
PageType -> ExtractorType routing into a bounded list of ExtractionTasks.
Pure - no I/O, no LLM call. Called by app/services/extraction.py, which
owns running the resulting tasks against a StructuredLLMProvider.

No LLM call decides whether a document should be processed - selection is
entirely metadata-driven (page_type, clean_text_length). See CLAUDE.md's
layering: this module doesn't call the network or an LLM provider itself,
same discipline app/discovery/* and app/crawl/crawl_planner.py already
follow for their own stages."""

from __future__ import annotations

import re
import uuid
from functools import partial
from typing import TypeVar
from urllib.parse import urlsplit

from app.discovery.classifier import classify, editorial_type
from app.domain.chunking import chunk_document
from app.domain.extraction import (
    PAGE_TYPE_EXTRACTORS,
    DocumentChunk,
    ExtractionPolicy,
    ExtractionTask,
    ExtractorType,
    make_task_id,
)
from app.domain.website_crawl import CleanDocument
from app.domain.website_discovery import PageType

T = TypeVar("T")

# Each extractor's sources, best first. Only these page types ever feed it
# (the same routing as PAGE_TYPE_EXTRACTORS, now with an order): an
# extractor without one of them gets fewer tasks, never filler.
EXTRACTOR_SOURCES: dict[ExtractorType, tuple[PageType, ...]] = {
    ExtractorType.COMPANY_PROFILE: (PageType.HOME, PageType.ABOUT, PageType.COMPANY),
    ExtractorType.PRODUCTS: (PageType.PRODUCTS, PageType.PRODUCT),
    ExtractorType.HIRING: (PageType.CAREERS, PageType.JOBS),
    ExtractorType.LEADERSHIP: (PageType.LEADERSHIP, PageType.TEAM, PageType.PEOPLE),
    ExtractorType.ENGINEERING: (PageType.ENGINEERING,),
}


def _routable(doc: CleanDocument, policy: ExtractionPolicy) -> bool:
    # An editorial URL never feeds an extractor, whatever page type it was
    # stored with: an article about founders is not the company's leadership
    # page. The one exception is the classifier's own: an editorial
    # section's engineering channel (/blog/engineering/...) for ENGINEERING.
    if doc.page_type not in PAGE_TYPE_EXTRACTORS:
        return False
    if _is_editorial(doc) and not (
        doc.page_type is PageType.ENGINEERING
        and classify(doc.normalized_url) is PageType.ENGINEERING
    ):
        return False
    return doc.clean_text_length >= policy.min_document_chars


def _is_editorial(doc: CleanDocument) -> bool:
    return any(editorial_type(url) is not None for url in (doc.normalized_url, doc.final_url))


def _source_key(extractor: ExtractorType, doc: CleanDocument) -> tuple[int, int, int, int, str]:
    """Best source first: the extractor's page-type order, then crawl depth,
    then the shallower URL (an overview at /products before /products/x),
    then the longer text, then the URL for a total order."""
    path_depth = len([part for part in urlsplit(doc.normalized_url).path.split("/") if part])
    return (
        EXTRACTOR_SOURCES[extractor].index(doc.page_type),
        doc.depth,
        path_depth,
        -doc.clean_text_length,
        doc.normalized_url,
    )


def _sources_by_extractor(
    documents: list[CleanDocument], policy: ExtractionPolicy
) -> dict[ExtractorType, list[CleanDocument]]:
    eligible = [doc for doc in documents if _routable(doc, policy)]
    by_extractor: dict[ExtractorType, list[CleanDocument]] = {}
    for extractor, page_types in EXTRACTOR_SOURCES.items():
        sources = [doc for doc in eligible if doc.page_type in page_types]
        sources.sort(key=partial(_source_key, extractor))
        by_extractor[extractor] = sources
    return by_extractor


def _round_robin(queues: list[list[T]], limit: int) -> list[T]:
    """One from each queue in turn, in queue order, until `limit` or empty."""
    taken: list[T] = []
    cursors = [0] * len(queues)
    while len(taken) < limit:
        progressed = False
        for index, queue in enumerate(queues):
            if len(taken) >= limit:
                break
            if cursors[index] < len(queue):
                taken.append(queue[cursors[index]])
                cursors[index] += 1
                progressed = True
        if not progressed:
            break
    return taken


def _language_subtag(language: str | None) -> str | None:
    if not language:
        return None
    return re.split(r"[-_]", language.strip().lower(), maxsplit=1)[0]


def _is_english(doc: CleanDocument) -> bool:
    # Unknown language (no <html lang>) counts as English: never drop a
    # document only because the page omitted its language.
    subtag = _language_subtag(doc.language)
    return subtag is None or subtag == "en"


def _site_is_english(documents: list[CleanDocument]) -> bool:
    """The homepage's language decides, as in discovery's locale filter; no
    homepage counts as English, like a missing <html lang> there."""
    home = next((doc for doc in documents if doc.page_type is PageType.HOME), None)
    return home is None or _is_english(home)


def _prefer_english(documents: list[CleanDocument]) -> list[CleanDocument]:
    """On an English site keep only English (or language-unknown) documents,
    so facts come from English pages. A non-English site keeps everything:
    one /en/ page must not become its only source."""
    if not _site_is_english(documents):
        return list(documents)
    english = [doc for doc in documents if _is_english(doc)]
    return english if english else list(documents)


def select_documents(
    documents: list[CleanDocument], *, policy: ExtractionPolicy
) -> list[CleanDocument]:
    """Deterministic, metadata-only selection under max_documents: each
    extractor's best remaining source in turn, so one category of page can't
    take every slot. No duplicate normalized_url."""
    documents = _prefer_english(documents)
    by_extractor = _sources_by_extractor(documents, policy)
    selected: list[CleanDocument] = []
    seen: set[str] = set()
    cursors = dict.fromkeys(by_extractor, 0)
    while len(selected) < policy.max_documents:
        progressed = False
        for extractor in ExtractorType:
            queue = by_extractor.get(extractor, [])
            while cursors[extractor] < len(queue) and (
                queue[cursors[extractor]].normalized_url in seen
            ):
                cursors[extractor] += 1
            if cursors[extractor] >= len(queue) or len(selected) >= policy.max_documents:
                continue
            doc = queue[cursors[extractor]]
            cursors[extractor] += 1
            selected.append(doc)
            seen.add(doc.normalized_url)
            progressed = True
        if not progressed:
            break
    return selected


def plan_tasks(
    documents: list[CleanDocument],
    *,
    document_ids: dict[str, uuid.UUID],
    policy: ExtractionPolicy,
) -> tuple[list[ExtractionTask], int]:
    """Returns (tasks, chunks_created). `document_ids` maps
    normalized_url -> the deterministic source_document_id already assigned
    for this document (see app/domain/extraction.py's
    assign_source_document_id) - the planner never invents ids itself.

    Each extractor takes chunks round-robin across its sources, best source
    first: first chunks of every source, then second chunks... - so one long
    article can't fill an extractor's quota before the homepage gets a task.
    The extractors then share max_total_tasks round-robin too."""
    selected = select_documents(documents, policy=policy)

    chunks_by_url: dict[str, list[DocumentChunk]] = {}
    chunks_created = 0
    for doc in selected:
        if chunks_created >= policy.max_total_chunks:
            break
        source_document_id = document_ids[doc.normalized_url]
        chunks = chunk_document(doc, source_document_id=source_document_id, policy=policy)
        chunks = chunks[: policy.max_total_chunks - chunks_created]
        chunks_by_url[doc.normalized_url] = chunks
        chunks_created += len(chunks)

    by_extractor = _sources_by_extractor(selected, policy)
    tasks_by_extractor: list[list[ExtractionTask]] = []
    for extractor in ExtractorType:
        queues = [chunks_by_url.get(doc.normalized_url, []) for doc in by_extractor[extractor]]
        chunks = _round_robin(queues, policy.per_extractor_task_limit)
        tasks_by_extractor.append(
            [
                ExtractionTask(
                    task_id=make_task_id(chunk.chunk_id, extractor),
                    extractor_type=extractor,
                    extractor_version=_extractor_version(extractor),
                    chunk=chunk,
                )
                for chunk in chunks
            ]
        )

    return _round_robin(tasks_by_extractor, policy.max_total_tasks), chunks_created


def _extractor_version(extractor_type: ExtractorType) -> str:
    from app.domain.extraction import EXTRACTOR_VERSIONS

    return EXTRACTOR_VERSIONS[extractor_type]
