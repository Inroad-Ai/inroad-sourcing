from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class SourceDocument(Base):
    """One cleaned, crawled page belonging to a research run. No raw HTML
    stored - only derived, bounded clean text and metadata (see
    app/crawl/content_cleaner.py). FK to research_runs only - never a
    cross-schema FK (see CLAUDE.md's Database rules)."""

    __tablename__ = "source_documents"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    research_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.research_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    normalized_url: Mapped[str] = mapped_column(Text, nullable=False)
    final_url: Mapped[str] = mapped_column(Text, nullable=False)
    canonical_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    page_type: Mapped[str] = mapped_column(Text, nullable=False)
    depth: Mapped[int] = mapped_column(Integer, nullable=False)
    http_status: Mapped[int] = mapped_column(Integer, nullable=False)
    content_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    raw_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    etag: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_modified: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    clean_content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    clean_text: Mapped[str] = mapped_column(Text, nullable=False)
    clean_text_length: Mapped[int] = mapped_column(Integer, nullable=False)
    original_clean_text_length: Mapped[int] = mapped_column(Integer, nullable=False)
    truncated: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # Other normalized_urls in this run whose clean content hashed the same
    # as this surviving document's - aliasing provenance, not thrown away
    # on dedup. See app/services/website_crawl.py.
    duplicate_of_urls: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )
    # "metadata" is reserved on SQLAlchemy's DeclarativeBase (it's
    # Base.metadata, the MetaData instance) - the Python attribute must be
    # named differently from the column.
    metadata_: Mapped[dict] = mapped_column("metadata", JSONB, nullable=False, server_default="{}")
    parent_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    language: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "research_run_id",
            "normalized_url",
            name="source_documents_research_run_id_normalized_url_key",
        ),
        # The only index this PR needs: every concrete query is "all
        # documents for this run" (app/db/source_document.py's
        # get_by_research_run_id). No raw_content_hash/clean_content_hash
        # indexes - no current query needs them, see the migration's
        # docstring.
        Index("source_documents_research_run_id_idx", "research_run_id"),
    )
