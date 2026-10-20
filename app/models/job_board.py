from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.job_board import JobProvider
from app.models.base import Base, in_list

JOB_PROVIDERS = tuple(provider.value for provider in JobProvider)


class JobBoard(Base):
    """A provider-hosted job listing: the stable parent of a set of
    job_postings. Deliberately not tied to a company or domain - that link
    lives in domain_job_boards, so a domain change or a board shared by two
    domains never duplicates or orphans jobs."""

    __tablename__ = "job_boards"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    region: Mapped[str] = mapped_column(Text, nullable=False)
    # As discovered; the exact value sent to the provider.
    board_token: Mapped[str] = mapped_column(Text, nullable=False)
    # Identity form (see app.domain.job_board.board_key). Equal to
    # board_token until a provider is verified case-insensitive.
    board_token_key: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # Freshness only (always GREATEST of the scan times seen).
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_complete_scan_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Watermark for absence processing: observed_at of the last scan whose
    # absences were counted. Guards against stale scans and the spacing rule.
    last_absence_evaluated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint(in_list("provider", JOB_PROVIDERS), name="job_boards_provider_check"),
        UniqueConstraint(
            "provider", "region", "board_token_key", name="job_boards_provider_region_token_key"
        ),
    )
