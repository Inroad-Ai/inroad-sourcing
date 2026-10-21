from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class SignalSourceAbsence(Base):
    """One 404/410 for a known source item's exact URL, in one provider
    attempt. Append-only. Removal is confirmed from these rows only
    (app.domain.signal_lifecycle.removal_confirmed): those observed after the
    item was last seen present."""

    __tablename__ = "signal_source_absences"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    source_item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.signal_source_items.id", ondelete="RESTRICT"),
        nullable=False,
    )
    attempt_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.signal_provider_attempts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    http_status: Mapped[int] = mapped_column(Integer, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("http_status IN (404, 410)", name="signal_source_absences_status_check"),
        UniqueConstraint(
            "source_item_id", "attempt_id", name="signal_source_absences_item_attempt_key"
        ),
    )
