from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, in_list

SITE_STATUSES = ("ok", "unreadable")
LABEL_VERDICTS = ("accepted", "none", "rejected")


class IndustryCompanyRaw(Base):
    """One company Explore may show, by website. Shared by every industry:
    the same row is read for climate tech and for robotics. Joined from the
    sources sourcing already reads; a live source wins over the company file.
    Not a companies table for other features: only Explore reads it."""

    __tablename__ = "industry_companies_raw"

    domain: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Where the description was read: a source name, or "homepage".
    description_source: Mapped[str | None] = mapped_column(Text, nullable=True)
    description_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    hints: Mapped[str | None] = mapped_column(Text, nullable=True)
    # [{"source": "yc", "url": "..."}], every source that named it.
    sources: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'"))
    # Of name + description: a label is redone only when this changes.
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    site_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            f"site_status IS NULL OR {in_list('site_status', SITE_STATUSES)}",
            name="industry_companies_raw_site_status_check",
        ),
    )


class IndustryLabel(Base):
    """What the sort step decided for one company, once for everybody: its
    industry and sub-industry from the approved list, the problem it solves,
    and the quote that proves it. `verdict` none: the model said it is in no
    listed industry. rejected: the answer failed a code check (unknown
    industry, a quote not in the text), and is redone when the text changes."""

    __tablename__ = "industry_labels"

    domain: Mapped[str] = mapped_column(Text, primary_key=True)
    # "core": the one sort across the listed industries. An industry a person
    # asked for is sorted on its own, so its slug is its scope.
    scope: Mapped[str] = mapped_column(Text, primary_key=True, server_default=text("'core'"))
    verdict: Mapped[str] = mapped_column(Text, nullable=False)
    industry_slug: Mapped[str | None] = mapped_column(Text, nullable=True)
    sub_industry: Mapped[str | None] = mapped_column(Text, nullable=True)
    problem: Mapped[str | None] = mapped_column(Text, nullable=True)
    one_line: Mapped[str | None] = mapped_column(Text, nullable=True)
    quote: Mapped[str | None] = mapped_column(Text, nullable=True)
    quote_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The company's own words on how it charges, when its page says it.
    charge: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    labeled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(in_list("verdict", LABEL_VERDICTS), name="industry_labels_verdict_check"),
        CheckConstraint(
            "verdict <> 'accepted' OR (industry_slug IS NOT NULL AND quote IS NOT NULL)",
            name="industry_labels_accepted_check",
        ),
        Index(
            "industry_labels_industry_idx",
            "industry_slug",
            postgresql_where=text("verdict = 'accepted'"),
        ),
    )
