from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class StructuredFact(Base):
    """One extracted, evidence-verified company fact. FK to research_runs
    only - never a cross-schema FK (see CLAUDE.md's Database rules).

    No subject/predicate columns - nothing in this PR's extractors
    produces or consumes a generic RDF-style triple; fact_type + typed
    value already carries full meaning for every extractor. No
    conflict_group_id - (research_run_id, fact_type, identity_key)
    already identifies the conflict group, so a separate stored id would
    just have to be kept in sync with something already derivable from
    existing columns. No unique constraint on (research_run_id, fact_type,
    identity_key): conflicting facts legitimately share that triple with
    differing `value` and must coexist, not be merged or rejected by a
    uniqueness constraint - see app/domain/fact_resolution.py."""

    __tablename__ = "structured_facts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    research_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.research_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    fact_type: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[dict] = mapped_column(JSONB, nullable=False)
    identity_key: Mapped[str] = mapped_column(Text, nullable=False)
    extractor: Mapped[str] = mapped_column(Text, nullable=False)
    extractor_version: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        # The one concrete query this PR has: "all facts for this run".
        # No (research_run_id, fact_type) composite - no current query
        # needs it; add one later alongside whatever concrete access
        # pattern requires it, not speculatively now.
        Index("structured_facts_research_run_id_idx", "research_run_id"),
    )
