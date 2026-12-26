from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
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

from app.models.base import Base, in_list

REFRESH_STATUSES = ("pending", "running", "completed", "failed")
PUBLISH_STATES = ("published", "held")


class IndustryRefresh(Base):
    """One industry's refresh for one day, and the package it built. The run
    lifecycle (status, attempt, lease) is the customer-search one. A completed
    refresh is then published (it gets the next version) or held (the old
    version stays until a person approves). Public data only: no user id."""

    __tablename__ = "industry_refreshes"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    industry_slug: Mapped[str] = mapped_column(Text, nullable=False)
    run_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    claim_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The package the pages read (schemas/package.py), and its totals.
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    totals: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    publish_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    hold_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            in_list("status", REFRESH_STATUSES), name="industry_refreshes_status_check"
        ),
        CheckConstraint(
            "status <> 'running' OR claim_expires_at IS NOT NULL",
            name="industry_refreshes_running_lease_check",
        ),
        CheckConstraint(
            f"publish_state IS NULL OR {in_list('publish_state', PUBLISH_STATES)}",
            name="industry_refreshes_publish_state_check",
        ),
        CheckConstraint(
            "(publish_state = 'published') = (version IS NOT NULL)",
            name="industry_refreshes_version_check",
        ),
        # One refresh per industry per day: the cron is safe to fire twice.
        UniqueConstraint("industry_slug", "run_date", name="industry_refreshes_industry_day_key"),
        Index(
            "industry_refreshes_version_key",
            "industry_slug",
            "version",
            unique=True,
            postgresql_where=text("version IS NOT NULL"),
        ),
        Index(
            "industry_refreshes_live_idx",
            "status",
            "claim_expires_at",
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
    )
