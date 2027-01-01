"""What a team page's reading may keep as a person."""

from __future__ import annotations

from app.extraction.extractors import _from_leaders
from app.extraction.schemas import EvidenceQuote, LeaderCandidate


class _Chunk:
    source_document_id = "doc"
    chunk_id = "chunk"


class _Task:
    extractor_type = "leadership"
    extractor_version = "v1"
    chunk = _Chunk()


def _leader(name: str, title: str | None) -> LeaderCandidate:
    return LeaderCandidate(name=name, title=title, evidence=[EvidenceQuote(quote=name)])


def test_a_page_title_is_not_a_leader_and_a_figure_is_not_a_role():
    kept = _from_leaders(
        _Task(),
        [
            _leader("Cookie Policy", None),
            _leader("Jane Example", "over £100bn"),
            _leader("Sam Example", "Chief Executive Officer"),
        ],
    )
    assert [fact.value for fact in kept] == [
        {"name": "Jane Example"},
        {"name": "Sam Example", "title": "Chief Executive Officer"},
    ]
