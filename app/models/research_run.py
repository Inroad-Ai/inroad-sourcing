from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, in_list

RESEARCH_RUN_STATUSES = ("pending", "running", "completed", "failed")


class ResearchRun(Base):
    """Sourcing's own execution record for one company-research request.
    Deliberately has no user_id or company_id FK - sourcing owns acquisition
    state, not product state, and a cross-service DB foreign key is not
    allowed here. The caller's own identifiers travel as opaque values
    (request_id) rather than typed references into another service's
    tables."""

    __tablename__ = "research_runs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    # Caller-supplied correlation/idempotency key. Opaque to sourcing: it
    # doesn't assume this is a UUID, just a string the caller won't reuse
    # for a different domain.
    request_id: Mapped[str] = mapped_column(Text, nullable=False)
    domain: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Serialized WebsiteDiscoveryResult (see app/domain/website_discovery.py
    # and app/db/discovery_result.py for the to_dict/from_dict boundary).
    # The domain type is never coupled to this column directly.
    discovery_result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # Serialized crawl summary ONLY (stats/warnings/timestamps) - never the
    # documents themselves, which live in sourcing.source_documents. See
    # app/db/crawl_result.py for the to_summary_dict/from_summary_dict
    # boundary.
    crawl_summary: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # Serialized extraction summary ONLY (counts/stats/warnings) - never
    # the facts/evidence themselves, which live in sourcing.structured_facts
    # and sourcing.evidence_excerpts. See app/db/extraction_result.py.
    extraction_summary: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # Serialized JobIngestionResult ONLY (per-board outcomes/counts) - never
    # the jobs themselves, which live in sourcing.job_postings. Null when
    # job ingestion is disabled. See app/db/jobs_summary.py.
    jobs_summary: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            in_list("status", RESEARCH_RUN_STATUSES), name="research_runs_status_check"
        ),
        # Idempotency backstop: the service layer checks first, but this
        # constraint is what actually prevents two concurrent requests with
        # the same request_id from both inserting.
        UniqueConstraint("request_id", name="research_runs_request_id_key"),
    )
