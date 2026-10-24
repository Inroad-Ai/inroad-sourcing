from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Integer, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

ERASURE_STATUSES = ("received", "completed")
DELETE_COUNT_COLUMNS = (
    "persons_deleted",
    "affiliations_deleted",
    "roles_deleted",
    "channels_deleted",
    "evidence_deleted",
    "absences_deleted",
    "revisions_deleted",
    "pages_deleted",
    "suppressions_added",
)

_COMPLETION_COLUMNS = ("completed_at", "executed_by", "fingerprint", *DELETE_COUNT_COLUMNS)


class PeopleErasureRequest(Base):
    """One erasure or opt-out request (DESIGN.md 18.1, D19): received, then
    completed exactly once by sourcing.people_erase in the same transaction
    that deletes and suppresses. Holds no personal data - `request_ref` is a
    shape-restricted ticket reference and `fingerprint` is a hash over the
    request's own suppression HMACs, used to make a retry idempotent."""

    __tablename__ = "people_erasure_requests"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    request_ref: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'received'"))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    executed_by: Mapped[str | None] = mapped_column(Text)
    fingerprint: Mapped[str | None] = mapped_column(Text)
    persons_deleted: Mapped[int | None] = mapped_column(Integer)
    affiliations_deleted: Mapped[int | None] = mapped_column(Integer)
    roles_deleted: Mapped[int | None] = mapped_column(Integer)
    channels_deleted: Mapped[int | None] = mapped_column(Integer)
    evidence_deleted: Mapped[int | None] = mapped_column(Integer)
    absences_deleted: Mapped[int | None] = mapped_column(Integer)
    revisions_deleted: Mapped[int | None] = mapped_column(Integer)
    pages_deleted: Mapped[int | None] = mapped_column(Integer)
    suppressions_added: Mapped[int | None] = mapped_column(Integer)

    __table_args__ = (
        CheckConstraint(
            "status IN ('received', 'completed')", name="people_erasure_requests_status_check"
        ),
        CheckConstraint(
            "request_ref ~ '^[A-Za-z0-9._:-]{1,64}$'",
            name="people_erasure_requests_ref_check",
        ),
        CheckConstraint(
            "(status = 'completed') = ("
            + " AND ".join(f"{column} IS NOT NULL" for column in _COMPLETION_COLUMNS)
            + ") AND (status = 'received') = ("
            + " AND ".join(f"{column} IS NULL" for column in _COMPLETION_COLUMNS)
            + ")",
            name="people_erasure_requests_completion_check",
        ),
        CheckConstraint(
            " AND ".join(f"({column} IS NULL OR {column} >= 0)" for column in DELETE_COUNT_COLUMNS),
            name="people_erasure_requests_counts_check",
        ),
        CheckConstraint(
            "fingerprint IS NULL OR fingerprint ~ '^[0-9a-f]{64}$'",
            name="people_erasure_requests_fingerprint_check",
        ),
        CheckConstraint(
            "executed_by IS NULL OR char_length(executed_by) BETWEEN 1 AND 63",
            name="people_erasure_requests_executed_by_check",
        ),
    )
