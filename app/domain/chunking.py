"""Deterministic, boundary-aware chunking of CleanDocument.clean_text into
bounded DocumentChunks for LLM extraction. Pure - no I/O, no randomness,
fully unit-testable in isolation.

CrawlPolicy.max_clean_text_chars (app/domain/website_crawl.py) is a
storage/processing bound, not an LLM prompt budget - this module is what
PR #5 adds to own that separate concern, chunking against whatever
clean_text actually made it to storage.

Chunks are never persisted. They're cheap to recompute deterministically
from a CleanDocument/SourceDocument plus ExtractionPolicy, and persisting
them would duplicate clean_text storage (already in source_documents) for
no query this PR needs."""

from __future__ import annotations

import uuid

from app.domain.extraction import DocumentChunk, ExtractionPolicy, make_chunk_id
from app.domain.website_crawl import CleanDocument


def chunk_document(
    document: CleanDocument,
    *,
    source_document_id: uuid.UUID,
    policy: ExtractionPolicy,
) -> list[DocumentChunk]:
    paragraphs = _split_paragraphs(document.clean_text)
    packed = _pack_paragraphs(paragraphs, policy=policy)

    chunks: list[DocumentChunk] = []
    for index, (text, start, end) in enumerate(packed):
        if index >= policy.max_chunks_per_document:
            break
        stripped = text.strip()
        if not stripped:
            continue
        chunk_id = make_chunk_id(source_document_id, index, stripped)
        chunks.append(
            DocumentChunk(
                chunk_id=chunk_id,
                source_document_id=source_document_id,
                source_url=document.final_url,
                page_type=document.page_type,
                chunk_index=index,
                text=stripped,
                start_offset=start,
                end_offset=end,
            )
        )
    return chunks


def _split_paragraphs(text: str) -> list[tuple[str, int, int]]:
    """Blank-line-delimited paragraphs, with each paragraph's original
    offset in `text` preserved (needed for start/end_offset bookkeeping
    during packing)."""
    paragraphs: list[tuple[str, int, int]] = []
    start = 0
    n = len(text)
    i = 0
    while i < n:
        # find next blank-line boundary (two or more consecutive newlines)
        boundary = text.find("\n\n", i)
        if boundary == -1:
            segment = text[start:n]
            if segment.strip():
                paragraphs.append((segment, start, n))
            break
        segment = text[start:boundary]
        if segment.strip():
            paragraphs.append((segment, start, boundary))
        # skip the run of blank-line whitespace
        j = boundary
        while j < n and text[j] in "\n\r \t":
            j += 1
        start = j
        i = j
    if not paragraphs and text.strip():
        paragraphs.append((text, 0, n))
    return paragraphs


def _pack_paragraphs(
    paragraphs: list[tuple[str, int, int]], *, policy: ExtractionPolicy
) -> list[tuple[str, int, int]]:
    """Greedily packs paragraphs into chunks up to max_chars_per_chunk,
    never splitting a paragraph unless it alone exceeds the limit (hard
    split as a fallback). Overlap is only applied across a hard split - a
    paragraph-aligned chunk boundary needs no overlap, since no mid-thought
    break occurred there."""
    packed: list[tuple[str, int, int]] = []
    current_parts: list[str] = []
    current_start: int | None = None
    current_end: int | None = None
    current_len = 0

    def flush() -> None:
        nonlocal current_parts, current_start, current_end, current_len
        if current_parts:
            assert current_start is not None
            assert current_end is not None
            packed.append(("\n\n".join(current_parts), current_start, current_end))
        current_parts = []
        current_start = None
        current_end = None
        current_len = 0

    for text, start, end in paragraphs:
        if len(text) > policy.max_chars_per_chunk:
            flush()
            packed.extend(_hard_split(text, start, policy=policy))
            continue

        projected = current_len + len(text) + (2 if current_parts else 0)
        if current_parts and projected > policy.max_chars_per_chunk:
            flush()

        if current_start is None:
            current_start = start
        current_end = end
        current_parts.append(text)
        current_len = sum(len(p) for p in current_parts) + 2 * (len(current_parts) - 1)

    flush()
    return packed


def _hard_split(
    text: str, base_offset: int, *, policy: ExtractionPolicy
) -> list[tuple[str, int, int]]:
    """A single paragraph larger than max_chars_per_chunk is split at fixed
    character boundaries, with chunk_overlap_chars repeated at the start of
    each subsequent piece - this is the only case overlap applies, since a
    hard split is the only case a real mid-thought break happens."""
    size = policy.max_chars_per_chunk
    overlap = policy.chunk_overlap_chars
    pieces: list[tuple[str, int, int]] = []
    pos = 0
    n = len(text)
    while pos < n:
        piece_start = max(0, pos - overlap) if pieces else pos
        piece_end = min(n, piece_start + size)
        pieces.append(
            (text[piece_start:piece_end], base_offset + piece_start, base_offset + piece_end)
        )
        if piece_end >= n:
            break
        pos = piece_end
    return pieces
