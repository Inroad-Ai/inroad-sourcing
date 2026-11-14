from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.funding import DateBasis
from app.models.base import Base, in_list

DATE_BASES = tuple(basis.value for basis in DateBasis)


class FundingRound(Base):
    """One funding round of one company, merged from every funding signal
    that reports it (app/domain/funding.py). Public data, rebuilt from the
    signals: a read model, never a source of truth of its own."""

    __tablename__ = "funding_rounds"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    domain: Mapped[str] = mapped_column(Text, nullable=False)
    company_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    stage: Mapped[str | None] = mapped_column(Text, nullable=True)
    amount_usd: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    announced_on: Mapped[date] = mapped_column(Date, nullable=False)
    date_basis: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(in_list("date_basis", DATE_BASES), name="funding_rounds_date_basis_check"),
        CheckConstraint("amount_usd IS NULL OR amount_usd > 0", name="funding_rounds_amount_check"),
        Index("funding_rounds_announced_idx", "announced_on", "id"),
        Index("funding_rounds_domain_idx", "domain", "announced_on"),
    )


class FundingRoundSource(Base):
    """A report of a round: a funding signal, or a company new to an
    investor's portfolio. Exactly one of the two. `signal_id` is a plain id,
    not a foreign key: no table outside the signal tables references them
    (tests/test_signal_migration.py)."""

    __tablename__ = "funding_round_sources"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    round_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.funding_rounds.id", ondelete="CASCADE"),
        nullable=False,
    )
    signal_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    portfolio_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.portfolio_entries.id", ondelete="CASCADE"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("signal_id", name="funding_round_sources_signal_key"),
        UniqueConstraint("portfolio_entry_id", name="funding_round_sources_entry_key"),
        CheckConstraint(
            "(signal_id IS NULL) <> (portfolio_entry_id IS NULL)",
            name="funding_round_sources_one_report_check",
        ),
        Index("funding_round_sources_round_idx", "round_id"),
    )


class FundingIndexProgress(Base):
    """How far the index has read funding signals, by (created_at, id)."""

    __tablename__ = "funding_index_progress"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    position_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    position_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
