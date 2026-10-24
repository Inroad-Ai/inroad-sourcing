from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.people_outcomes import PeopleCollectionStatus, PeopleRunErrorCode
from app.models.base import Base, in_list

RUN_STATUSES = ("pending", "running", "completed", "failed")
COLLECTION_STATUSES = tuple(status.value for status in PeopleCollectionStatus)
RUN_ERROR_CODES = tuple(code.value for code in PeopleRunErrorCode)


class PeopleRun(Base):
    """One people-collection request (PR #8). Claim fencing as in
    signal_runs: `attempt` is the run-claim token, `claim_expires_at` lets a
    crashed worker's run be taken over. Carries no personal data and no
    summary blob: per-provider outcomes live on people_provider_attempts."""

    __tablename__ = "people_runs"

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
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("people_runs_request_id_key", "request_id", unique=True),
        Index(
            "people_runs_running_claim_idx",
            "claim_expires_at",
            postgresql_where=text("status = 'running'"),
        ),
        Index(
            "people_runs_pending_created_idx",
            "created_at",
            postgresql_where=text("status = 'pending'"),
        ),
        Index("people_runs_created_idx", "created_at"),
        CheckConstraint(in_list("status", RUN_STATUSES), name="people_runs_status_check"),
        CheckConstraint(
            f"collection_status IS NULL OR {in_list('collection_status', COLLECTION_STATUSES)}",
            name="people_runs_collection_status_check",
        ),
        CheckConstraint(
            f"error_code IS NULL OR {in_list('error_code', RUN_ERROR_CODES)}",
            name="people_runs_error_code_check",
        ),
        CheckConstraint(
            "(status = 'failed') = (error_code IS NOT NULL)", name="people_runs_failed_check"
        ),
        CheckConstraint(
            "(error_code IS NULL) = (error_message IS NULL)",
            name="people_runs_error_pair_check",
        ),
        CheckConstraint(
            "error_message IS NULL OR char_length(error_message) <= 200",
            name="people_runs_error_message_length_check",
        ),
        CheckConstraint(
            "status <> 'completed' OR collection_status IN ('ok', 'partial')",
            name="people_runs_completed_check",
        ),
        CheckConstraint(
            "status <> 'running' OR claim_expires_at IS NOT NULL",
            name="people_runs_running_check",
        ),
        CheckConstraint(
            "char_length(request_id) BETWEEN 1 AND 255", name="people_runs_request_id_check"
        ),
        CheckConstraint("char_length(domain) BETWEEN 1 AND 253", name="people_runs_domain_check"),
        CheckConstraint("attempt >= 0", name="people_runs_attempt_check"),
    )
