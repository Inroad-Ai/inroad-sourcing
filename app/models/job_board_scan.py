from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.job_board import ScanOutcome
from app.models.base import Base, in_list

SCAN_OUTCOMES = tuple(outcome.value for outcome in ScanOutcome)


class JobBoardScan(Base):
    """One applied scan of a board: the audit trail and the idempotency key
    for (run, board). FK to research_runs is SET NULL, not CASCADE - job
    history must outlive the run that produced it."""

    __tablename__ = "job_board_scans"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    board_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.job_boards.id", ondelete="CASCADE"),
        nullable=False,
    )
    research_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.research_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    # When the scan began (clamped to the DB clock) - the ordering time.
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    # Generic ScanReason code; never a raw exception string.
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    stats: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(in_list("outcome", SCAN_OUTCOMES), name="job_board_scans_outcome_check"),
        UniqueConstraint(
            "research_run_id", "board_id", name="job_board_scans_research_run_id_board_id_key"
        ),
        Index("job_board_scans_board_id_idx", "board_id"),
    )
