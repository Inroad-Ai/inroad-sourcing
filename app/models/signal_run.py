from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.signal_outcomes import CollectionStatus, RunErrorCode
from app.models.base import Base, in_list

SIGNAL_RUN_STATUSES = ("pending", "running", "completed", "failed")
COLLECTION_STATUSES = tuple(status.value for status in CollectionStatus)
RUN_ERROR_CODES = tuple(code.value for code in RunErrorCode)


class SignalRun(Base):
    """One company-signal collection request. Same lifecycle and request_id
    idempotency as research_runs, plus run-claim fencing: `attempt` is
    incremented by every claim, and only the attempt that holds the claim may
    finish the run (app/db/signal_run.py). A worker that died leaves a claim
    that expires and can be taken over - unlike research_runs, a crashed
    signal run is recoverable."""

    __tablename__ = "signal_runs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    request_id: Mapped[str] = mapped_column(Text, nullable=False)
    domain: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    claim_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    collection_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Public and generic (RUN_ERROR_MESSAGES); never exception text.
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(in_list("status", SIGNAL_RUN_STATUSES), name="signal_runs_status_check"),
        CheckConstraint(
            f"collection_status IS NULL OR {in_list('collection_status', COLLECTION_STATUSES)}",
            name="signal_runs_collection_status_check",
        ),
        CheckConstraint(
            f"error_code IS NULL OR {in_list('error_code', RUN_ERROR_CODES)}",
            name="signal_runs_error_code_check",
        ),
        CheckConstraint("attempt >= 0", name="signal_runs_attempt_check"),
        CheckConstraint(
            "(status = 'failed') = (error_code IS NOT NULL)", name="signal_runs_failed_check"
        ),
        CheckConstraint(
            "(error_code IS NULL) = (error_message IS NULL)", name="signal_runs_error_pair_check"
        ),
        CheckConstraint(
            "status <> 'completed' OR collection_status IN ('ok', 'partial')",
            name="signal_runs_completed_check",
        ),
        CheckConstraint(
            "status <> 'running' OR claim_expires_at IS NOT NULL",
            name="signal_runs_running_claim_check",
        ),
        UniqueConstraint("request_id", name="signal_runs_request_id_key"),
        # The recovery sweep's two queries (app/db/signal_run.py).
        Index(
            "signal_runs_running_claim_idx",
            "claim_expires_at",
            postgresql_where=text("status = 'running'"),
        ),
        Index(
            "signal_runs_pending_created_idx",
            "created_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )
