"""app/domain/evidence.py: deterministic presence/grounding verification.

Per that module's own docstring, these tests assert only what the layer
actually guarantees - that a claimed quote is or is not a verbatim
(whitespace/Unicode-normalized) substring of the specific chunk it claims
to come from. No test here asserts anything about semantic meaning or
intent; see test_prompt_injection.py for the explicit regression test
documenting that this layer does NOT understand semantics, only
presence."""

from __future__ import annotations

import uuid

from app.domain.evidence import verify_evidence
from app.domain.extraction import DocumentChunk, EvidenceReference, ExtractionPolicy
from app.domain.website_discovery import PageType


def _chunk(text: str, *, chunk_index: int = 0) -> DocumentChunk:
    return DocumentChunk(
        chunk_id="chunk-1",
        source_document_id=uuid.uuid4(),
        source_url="https://a.com/about",
        page_type=PageType.ABOUT,
        chunk_index=chunk_index,
        text=text,
        start_offset=0,
        end_offset=len(text),
    )


def test_exact_quote_is_verified():
    chunk = _chunk("Acme builds payment infrastructure for online businesses.")
    evidence = EvidenceReference(quote="Acme builds payment infrastructure")
    result = verify_evidence(evidence, chunk=chunk, policy=ExtractionPolicy())
    assert result is not None
    assert result.excerpt == "Acme builds payment infrastructure"
    assert result.source_document_id == chunk.source_document_id


def test_whitespace_normalized_quote_is_verified():
    chunk = _chunk("Acme   builds\npayment   infrastructure.")
    evidence = EvidenceReference(quote="Acme builds payment infrastructure.")
    result = verify_evidence(evidence, chunk=chunk, policy=ExtractionPolicy())
    assert result is not None


def test_invented_quote_is_rejected():
    """The real, mechanical guarantee this layer provides: a quote that
    never appeared anywhere in the source chunk is rejected. This is NOT
    a semantic check - see test_prompt_injection.py for the case where a
    quote IS present but doesn't actually support the claim."""
    chunk = _chunk("Acme builds payment infrastructure for online businesses.")
    evidence = EvidenceReference(quote="Acme uses Kubernetes for everything")
    result = verify_evidence(evidence, chunk=chunk, policy=ExtractionPolicy())
    assert result is None


def test_quote_from_a_different_chunk_is_rejected():
    """Verification only ever checks against the specific chunk the
    candidate was extracted from - a quote that is real text, but lifted
    from a different document/chunk, must still be rejected."""
    other_chunk_text = "This chunk is from a completely different page about careers."
    chunk = _chunk("Acme builds payment infrastructure for online businesses.")
    evidence = EvidenceReference(quote="completely different page about careers")
    assert "completely different page" in other_chunk_text
    result = verify_evidence(evidence, chunk=chunk, policy=ExtractionPolicy())
    assert result is None


def test_empty_evidence_is_rejected():
    chunk = _chunk("Some real content.")
    evidence = EvidenceReference(quote="")
    result = verify_evidence(evidence, chunk=chunk, policy=ExtractionPolicy())
    assert result is None


def test_whitespace_only_evidence_is_rejected():
    chunk = _chunk("Some real content.")
    evidence = EvidenceReference(quote="   ")
    result = verify_evidence(evidence, chunk=chunk, policy=ExtractionPolicy())
    assert result is None


def test_oversized_evidence_is_rejected():
    chunk = _chunk("x" * 10_000)
    policy = ExtractionPolicy(max_evidence_excerpt_chars=50)
    evidence = EvidenceReference(quote="x" * 1000)
    result = verify_evidence(evidence, chunk=chunk, policy=policy)
    assert result is None


def test_offsets_present_when_normalization_is_a_no_op():
    text = "Acme builds payment infrastructure for online businesses."
    chunk = _chunk(text)
    evidence = EvidenceReference(quote="payment infrastructure")
    result = verify_evidence(evidence, chunk=chunk, policy=ExtractionPolicy())
    assert result is not None
    assert result.start_offset is not None
    assert result.end_offset is not None
    assert text[result.start_offset : result.end_offset] == "payment infrastructure"


def test_offsets_absent_when_normalization_changes_text():
    """Whitespace collapsing changes the text's length/positions, so no
    offsets should be invented even though the quote is verified."""
    chunk = _chunk("Acme   builds\npayment   infrastructure.")
    evidence = EvidenceReference(quote="Acme builds payment infrastructure.")
    result = verify_evidence(evidence, chunk=chunk, policy=ExtractionPolicy())
    assert result is not None
    assert result.start_offset is None
    assert result.end_offset is None


def test_chunk_index_carried_onto_verified_evidence():
    chunk = _chunk("Some content.", chunk_index=3)
    evidence = EvidenceReference(quote="Some content.")
    result = verify_evidence(evidence, chunk=chunk, policy=ExtractionPolicy())
    assert result is not None
    assert result.chunk_index == 3
