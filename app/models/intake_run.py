"""One run of one scheduled intake (Hacker News, a company register, a job
feed...). Written by app/jobs/intake_runs.py, read by the admin panel."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.intake_log import IntakeStatus
from app.models.base import Base, in_list


class IntakeRun(Base):
    __tablename__ = "intake_runs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    source: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    # A code, never an exception's text.
    reason: Mapped[str | None] = mapped_column(Text)
    counts: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'"))
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(in_list("status", tuple(IntakeStatus)), name="intake_runs_status_check"),
        Index("intake_runs_source_started_idx", "source", "started_at"),
    )
