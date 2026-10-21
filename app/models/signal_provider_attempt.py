from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, in_list
from app.models.signal_collection_state import FAILURE_CODES, RECORDED_OUTCOMES

SIGNAL_FAILURE_OUTCOMES = ("failed", "partial")


class SignalProviderAttempt(Base):
    """One applied provider attempt: the audit trail of every collection and
    the idempotency key for a batch, (run, provider, lease epoch). Append-only
    (a trigger refuses updates other than the run FK's SET NULL, and
    deletes)."""

    __tablename__ = "signal_provider_attempts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    signal_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.signal_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    domain: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    lease_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    failure_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    classifier_version: Mapped[str] = mapped_column(Text, nullable=False)
    stats: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            in_list("outcome", RECORDED_OUTCOMES), name="signal_provider_attempts_outcome_check"
        ),
        CheckConstraint(
            f"failure_code IS NULL OR {in_list('failure_code', FAILURE_CODES)}",
            name="signal_provider_attempts_failure_code_check",
        ),
        CheckConstraint(
            f"({in_list('outcome', SIGNAL_FAILURE_OUTCOMES)}) = (failure_code IS NOT NULL)",
            name="signal_provider_attempts_failure_pair_check",
        ),
        ForeignKeyConstraint(
            ["domain", "provider"],
            [
                "sourcing.signal_collection_states.domain",
                "sourcing.signal_collection_states.provider",
            ],
            ondelete="RESTRICT",
            name="signal_provider_attempts_state_fkey",
        ),
        UniqueConstraint(
            "signal_run_id",
            "provider",
            "lease_epoch",
            name="signal_provider_attempts_run_provider_epoch_key",
        ),
    )
