from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Index, Integer, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class PortfolioEntry(Base):
    """A company an investor lists on its own portfolio page
    (app/domain/investors.py). `baseline` marks the entries already there at
    the investor's first read: their investment date is unknown. An entry
    found later is new to the portfolio, first seen at `first_seen_at`."""

    __tablename__ = "portfolio_entries"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    investor_slug: Mapped[str] = mapped_column(Text, nullable=False)
    domain: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str | None] = mapped_column(Text, nullable=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    baseline: Mapped[bool] = mapped_column(Boolean, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Set by the first complete read that lacked it; gone after a second, a
    # week or more later (the same rule as job postings).
    missing_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    gone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When the company's home and careers pages were read for job boards.
    boards_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    boards_found: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Where the company's site lives when the listed one redirects there
    # ("alan.eu" -> "alan.com"); its job boards are recorded under this one.
    site_domain: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("investor_slug", "domain", name="portfolio_entries_investor_domain_key"),
        Index("portfolio_entries_domain_idx", "domain"),
        Index("portfolio_entries_site_domain_idx", "site_domain"),
        Index(
            "portfolio_entries_unchecked_idx",
            "first_seen_at",
            postgresql_where=text("boards_checked_at IS NULL AND gone_at IS NULL"),
        ),
    )


class InvestorRead(Base):
    """Progress per investor: when its page was last read, and how."""

    __tablename__ = "investor_reads"

    investor_slug: Mapped[str] = mapped_column(Text, primary_key=True)
    first_read_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_read_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_outcome: Mapped[str] = mapped_column(Text, nullable=False)
    last_entries: Mapped[int] = mapped_column(Integer, nullable=False)
