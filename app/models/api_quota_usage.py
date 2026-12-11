"""Requests made to each external API per quota window (app/domain/api_quota.py)."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import CheckConstraint, Date, DateTime, Integer, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.api_quota import PERIODS
from app.models.base import Base, in_list


class ApiQuotaUsage(Base):
    __tablename__ = "api_quota_usage"

    source: Mapped[str] = mapped_column(Text, primary_key=True)
    period: Mapped[str] = mapped_column(Text, primary_key=True)
    period_start: Mapped[date] = mapped_column(Date, primary_key=True)
    used: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        CheckConstraint(in_list("period", PERIODS), name="api_quota_usage_period_check"),
        CheckConstraint("used >= 0", name="api_quota_usage_used_check"),
    )
