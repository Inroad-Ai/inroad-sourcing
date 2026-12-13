from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, in_list

JOB_STATUSES = ("open", "closed")
# The text app/pipelines/founder_customers/db/company_leads.py matches. The
# query has to write this exact expression for Postgres to use job_postings_search_idx.
# Spelled as Postgres stores it, so the model and the database compare equal.
SEARCH_DOCUMENT = (
    "to_tsvector('english'::regconfig, "
    "(title || ' '::text) || COALESCE(description_text, ''::text))"
)
SEARCH_WHERE = "status = 'open'"


class JobPosting(Base):
    """One normalized job on one board. See app/db/job_ingest.py for the
    lifecycle rules that govern the timestamp and streak columns."""

    __tablename__ = "job_postings"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    board_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.job_boards.id", ondelete="CASCADE"),
        nullable=False,
    )
    external_id: Mapped[str] = mapped_column(Text, nullable=False)

    # Normalized contract (app.domain.job_board.NormalizedJob).
    title: Mapped[str] = mapped_column(Text, nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    locations: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'")
    )
    workplace_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    department: Mapped[str | None] = mapped_column(Text, nullable=True)
    employment_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    provider_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    description_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    country: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)

    # Lifecycle. All times are scan observed_at values, never row-write times.
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'open'"))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    missed_scans: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    missed_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(in_list("status", JOB_STATUSES), name="job_postings_status_check"),
        CheckConstraint(
            "(status = 'closed') = (closed_at IS NOT NULL)", name="job_postings_closed_at_check"
        ),
        CheckConstraint("missed_scans >= 0", name="job_postings_missed_scans_check"),
        # Also serves the board_id foreign key and "jobs on this board".
        UniqueConstraint("board_id", "external_id", name="job_postings_board_id_external_id_key"),
        # Description retention (app/db/job_retention.py): only rows that
        # still hold text, so it stays about as small as the open jobs.
        Index(
            "job_postings_retention_idx",
            "last_seen_at",
            postgresql_where=text("description_text IS NOT NULL"),
        ),
        # Full-text search over open posts (customer search).
        Index(
            "job_postings_search_idx",
            text(SEARCH_DOCUMENT),
            postgresql_using="gin",
            postgresql_where=text(SEARCH_WHERE),
        ),
    )
