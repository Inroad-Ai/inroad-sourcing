from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class PeoplePageObservation(Base):
    """One qualifying scan of a people page (D20): fetched over the network
    in the attempt that wrote it, confidently and fully parsed (not
    truncated, unsupported, zero-person or ambiguous), under that attempt's
    fenced lease. Each row is one independent observation of the exact
    revision - the evidence absence transitions are derived from (never the
    revision's observation window). Append-only; deleted only by retention
    and erasure, with its revision."""

    __tablename__ = "people_page_observations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    revision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.people_page_revisions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    people_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sourcing.people_runs.id", ondelete="SET NULL")
    )
    lease_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    extractor_version: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        # One observation per page revision per applied attempt: a replayed
        # batch (same run, same epoch) can never add a second one.
        Index(
            "people_page_observations_scan_key",
            "revision_id",
            "people_run_id",
            "lease_epoch",
            unique=True,
        ),
        Index("people_page_observations_chronology_idx", "revision_id", "observed_at"),
        Index("people_page_observations_observed_idx", "observed_at"),
        Index("people_page_observations_run_idx", "people_run_id"),
        CheckConstraint("lease_epoch >= 1", name="people_page_observations_epoch_check"),
        CheckConstraint(
            "char_length(extractor_version) BETWEEN 1 AND 16",
            name="people_page_observations_extractor_version_check",
        ),
    )
