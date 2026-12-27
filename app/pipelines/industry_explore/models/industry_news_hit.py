from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Index,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class IndustryNewsHit(Base):
    """A public news result found by searching for an industry's funding,
    launches and hiring. The build turns one into news when it names a
    company of the industry."""

    __tablename__ = "industry_news_hits"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    industry_slug: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    host: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The date stated in the result, else the day it was found.
    happened_on: Mapped[date] = mapped_column(Date, nullable=False)
    dated: Mapped[bool] = mapped_column(nullable=False, default=False)
    query: Mapped[str] = mapped_column(Text, nullable=False)
    found_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_industry_news_hits_industry_slug", "industry_slug"),
        UniqueConstraint("industry_slug", "url", name="industry_news_hits_url_key"),
        CheckConstraint(
            "kind IN ('funding', 'launch', 'hiring', 'other')", name="industry_news_hits_kind_check"
        ),
    )
