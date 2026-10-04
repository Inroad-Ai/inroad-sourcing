"""app/domain/chunking.py: short documents stay one chunk, long documents
split deterministically with boundary preservation and overlap, no empty
chunks, stable chunk ids, source-document provenance preserved, total
chunk budget enforced."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.domain.chunking import chunk_document
from app.domain.extraction import ExtractionPolicy
from app.domain.website_crawl import CleanDocument
from app.domain.website_discovery import PageType


def _doc(clean_text: str) -> CleanDocument:
    return CleanDocument(
        url="https://a.com/about",
        final_url="https://a.com/about",
        normalized_url="https://a.com/about",
        canonical_url=None,
        page_type=PageType.ABOUT,
        depth=0,
        http_status=200,
        content_type="text/html",
        fetched_at=datetime.now(UTC),
        raw_size_bytes=len(clean_text),
        etag=None,
        last_modified=None,
        raw_content_hash="h",
        clean_content_hash="c",
        clean_text=clean_text,
        clean_text_length=len(clean_text),
        original_clean_text_length=len(clean_text),
        truncated=False,
        title=None,
        description=None,
        language=None,
        parent_url=None,
    )


def test_short_document_is_one_chunk():
    doc = _doc("A short paragraph about the company.")
    policy = ExtractionPolicy()
    chunks = chunk_document(doc, source_document_id=uuid.uuid4(), policy=policy)
    assert len(chunks) == 1
    assert chunks[0].text == "A short paragraph about the company."
    assert chunks[0].chunk_index == 0


def test_long_document_splits_into_multiple_chunks():
    paragraphs = [f"Paragraph {i}. " * 50 for i in range(10)]
    text = "\n\n".join(paragraphs)
    policy = ExtractionPolicy(max_chars_per_chunk=500)
    doc = _doc(text)
    chunks = chunk_document(doc, source_document_id=uuid.uuid4(), policy=policy)
    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk.text) <= 500 + 10  # small slack for paragraph joins


def test_paragraph_boundaries_preserved_when_possible():
    text = "First paragraph.\n\nSecond paragraph.\n\nThird paragraph."
    policy = ExtractionPolicy(max_chars_per_chunk=1000)
    doc = _doc(text)
    chunks = chunk_document(doc, source_document_id=uuid.uuid4(), policy=policy)
    assert len(chunks) == 1
    assert "First paragraph." in chunks[0].text
    assert "Third paragraph." in chunks[0].text


def test_hard_split_applies_overlap():
    text = "word " * 2000  # one giant "paragraph", forces a hard split
    policy = ExtractionPolicy(max_chars_per_chunk=1000, chunk_overlap_chars=100)
    doc = _doc(text)
    chunks = chunk_document(doc, source_document_id=uuid.uuid4(), policy=policy)
    assert len(chunks) > 1
    # Each chunk after the first should share its leading ~100 chars with
    # the tail of the previous chunk - a direct check that overlap text
    # repeats across the boundary.
    overlap_tail = chunks[0].text[-100:]
    assert overlap_tail in chunks[1].text


def test_no_empty_chunks_produced():
    text = "Real content.\n\n\n\n\n\nMore real content."
    doc = _doc(text)
    chunks = chunk_document(doc, source_document_id=uuid.uuid4(), policy=ExtractionPolicy())
    assert all(c.text.strip() for c in chunks)


def test_blank_document_produces_no_chunks():
    doc = _doc("   \n\n   \n\n   ")
    chunks = chunk_document(doc, source_document_id=uuid.uuid4(), policy=ExtractionPolicy())
    assert chunks == []


def test_chunk_ids_are_stable_across_calls():
    doc = _doc("Some stable content here.")
    source_id = uuid.uuid4()
    chunks_a = chunk_document(doc, source_document_id=source_id, policy=ExtractionPolicy())
    chunks_b = chunk_document(doc, source_document_id=source_id, policy=ExtractionPolicy())
    assert [c.chunk_id for c in chunks_a] == [c.chunk_id for c in chunks_b]


def test_chunk_ids_differ_for_different_source_documents():
    doc = _doc("Some stable content here.")
    chunks_a = chunk_document(doc, source_document_id=uuid.uuid4(), policy=ExtractionPolicy())
    chunks_b = chunk_document(doc, source_document_id=uuid.uuid4(), policy=ExtractionPolicy())
    assert chunks_a[0].chunk_id != chunks_b[0].chunk_id


def test_chunk_carries_source_document_provenance():
    source_id = uuid.uuid4()
    doc = _doc("Some content.")
    chunks = chunk_document(doc, source_document_id=source_id, policy=ExtractionPolicy())
    assert chunks[0].source_document_id == source_id
    assert chunks[0].source_url == doc.final_url
    assert chunks[0].page_type == doc.page_type


def test_max_chunks_per_document_enforced():
    paragraphs = [f"Paragraph {i}. " * 50 for i in range(20)]
    text = "\n\n".join(paragraphs)
    policy = ExtractionPolicy(max_chars_per_chunk=500, max_chunks_per_document=3)
    doc = _doc(text)
    chunks = chunk_document(doc, source_document_id=uuid.uuid4(), policy=policy)
    assert len(chunks) <= 3
