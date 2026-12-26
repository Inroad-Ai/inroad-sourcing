from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class IndustryAlias(Base):
    """Typed words the model matched to an industry we have ("healthcare" is
    health-tech), so the same words never need a second model call."""

    __tablename__ = "industry_aliases"

    words: Mapped[str] = mapped_column(Text, primary_key=True)
    slug: Mapped[str] = mapped_column(
        Text, ForeignKey("sourcing.industry_definitions.slug", ondelete="CASCADE"), nullable=False
    )
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
