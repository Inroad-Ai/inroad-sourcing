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

import uuid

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

# Page types with no extractor mapping are excluded outright - see
# PAGE_TYPE_EXTRACTORS's own docstring for why these specifically are not
# routed anywhere in this PR.
_ROUTABLE_PAGE_TYPES = frozenset(PAGE_TYPE_EXTRACTORS.keys())

# Deterministic selection priority: profile/product/engineering/hiring/
# leadership pages ordered by how centrally they usually carry the facts
# each extractor cares about, not by page_type alphabetically.
_PAGE_TYPE_PRIORITY: dict[PageType, int] = {
    PageType.ABOUT: 0,
    PageType.COMPANY: 1,
    PageType.HOME: 2,
    PageType.PRODUCT: 3,
    PageType.PRODUCTS: 4,
    PageType.ENGINEERING: 5,
    PageType.CAREERS: 6,
    PageType.JOBS: 7,
    PageType.TEAM: 8,
    PageType.LEADERSHIP: 9,
    PageType.PEOPLE: 10,
}


def select_documents(
    documents: list[CleanDocument], *, policy: ExtractionPolicy
) -> list[CleanDocument]:
    """Deterministic, metadata-only filtering + ordering + cap. No
    randomness, no duplicate normalized_url (crawl-time dedup already
    guarantees that via duplicate_of_urls)."""
    eligible = [
        doc
        for doc in documents
        if doc.page_type in _ROUTABLE_PAGE_TYPES
        and doc.clean_text_length >= policy.min_document_chars
    ]
    ordered = sorted(
        eligible,
        key=lambda d: (
            _PAGE_TYPE_PRIORITY.get(d.page_type, 999),
            d.depth,
            -d.clean_text_length,
            d.normalized_url,
        ),
    )
    return ordered[: policy.max_documents]


def plan_tasks(
    documents: list[CleanDocument],
    *,
    document_ids: dict[str, uuid.UUID],
    policy: ExtractionPolicy,
) -> tuple[list[ExtractionTask], int]:
    """Returns (tasks, chunks_created). `document_ids` maps
    normalized_url -> the deterministic source_document_id already assigned
    for this document (see app/domain/extraction.py's
    assign_source_document_id) - the planner never invents ids itself."""
    selected = select_documents(documents, policy=policy)

    all_chunks: list[DocumentChunk] = []
    for doc in selected:
        source_document_id = document_ids[doc.normalized_url]
        chunks = chunk_document(doc, source_document_id=source_document_id, policy=policy)
        all_chunks.extend(chunks)
        if len(all_chunks) >= policy.max_total_chunks:
            break
    all_chunks = all_chunks[: policy.max_total_chunks]
    chunks_created = len(all_chunks)

    tasks_by_extractor: dict[ExtractorType, list[ExtractionTask]] = {}
    for chunk in all_chunks:
        for extractor_type in PAGE_TYPE_EXTRACTORS.get(chunk.page_type, ()):
            bucket = tasks_by_extractor.setdefault(extractor_type, [])
            if len(bucket) >= policy.per_extractor_task_limit:
                continue
            task = ExtractionTask(
                task_id=make_task_id(chunk.chunk_id, extractor_type),
                extractor_type=extractor_type,
                extractor_version=_extractor_version(extractor_type),
                chunk=chunk,
            )
            bucket.append(task)

    tasks: list[ExtractionTask] = []
    for extractor_type in ExtractorType:
        tasks.extend(tasks_by_extractor.get(extractor_type, []))

    tasks = tasks[: policy.max_total_tasks]
    return tasks, chunks_created


def _extractor_version(extractor_type: ExtractorType) -> str:
    from app.domain.extraction import EXTRACTOR_VERSIONS

    return EXTRACTOR_VERSIONS[extractor_type]
