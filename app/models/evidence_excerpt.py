from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class EvidenceExcerpt(Base):
    """One deterministically-verified evidence excerpt supporting a
    StructuredFact. FK to structured_facts (cascade) and to
    source_documents (cascade) - never a cross-schema FK.

    `excerpt` is bounded by ExtractionPolicy.max_evidence_excerpt_chars at
    the application layer before insert - never the entire clean_text of
    a source document, which already lives in sourcing.source_documents
    and is never duplicated here."""

    __tablename__ = "evidence_excerpts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    fact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.structured_facts.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.source_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    excerpt: Mapped[str] = mapped_column(Text, nullable=False)
    chunk_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    start_offset: Mapped[int | None] = mapped_column(Integer, nullable=True)
    end_offset: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("evidence_excerpts_fact_id_idx", "fact_id"),
        Index("evidence_excerpts_source_document_id_idx", "source_document_id"),
    )
