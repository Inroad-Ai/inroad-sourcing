from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Integer, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, in_list
from app.models.job_board import JOB_PROVIDERS


class AtsBoard(Base):
    """What the last probe found for one company domain: its best ATS board,
    or nothing (provider, slug and job_count null). One row per domain, so a
    domain with no board is not probed again until checked_at is stale."""

    __tablename__ = "ats_boards"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    domain: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str | None] = mapped_column(Text, nullable=True)
    slug: Mapped[str | None] = mapped_column(Text, nullable=True)
    job_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("domain", name="ats_boards_domain_key"),
        CheckConstraint(
            f"provider is null or {in_list('provider', JOB_PROVIDERS)}",
            name="ats_boards_provider_check",
        ),
    )
