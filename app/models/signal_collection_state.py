from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Integer, Text, func, text
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.signal_outcomes import ProviderOutcome
from app.domain.signals import SignalFailureCode, SignalProvider
from app.models.base import Base, in_list

SIGNAL_PROVIDERS = tuple(provider.value for provider in SignalProvider)
RECORDED_OUTCOMES = tuple(
    outcome.value
    for outcome in ProviderOutcome
    if outcome not in (ProviderOutcome.DISABLED, ProviderOutcome.SKIPPED)
)
FAILURE_CODES = tuple(code.value for code in SignalFailureCode)


class SignalCollectionState(Base):
    """One row per (domain, provider): the collection lease, its fencing
    token, and the last attempt's outcome. It is also the row every batch for
    that pair locks first, which is what serializes them (the same pattern as
    job_boards in PR #6). See app/db/signal_lease.py."""

    __tablename__ = "signal_collection_states"

    domain: Mapped[str] = mapped_column(Text, primary_key=True)
    provider: Mapped[str] = mapped_column(Text, primary_key=True)
    lease_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.signal_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Fencing token: incremented by every acquisition, never decremented.
    lease_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_attempt_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.signal_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    last_attempt_outcome: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_failure_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Start of the last attempt whose data was usable (succeeded, no_sources,
    # partial) / complete (succeeded, no_sources). Recollection skips key on
    # the complete one, so a partial collection is retried.
    last_usable_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_complete_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    # First-party rows only: the company identity last observed on its own
    # site (app.domain.signal_batch.CompanyIdentity) - what GDELT queries by.
    # Follows the newest observation, never a late older one.
    company_site: Mapped[str | None] = mapped_column(Text, nullable=True)
    company_names: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'")
    )
    identity_observed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            in_list("provider", SIGNAL_PROVIDERS), name="signal_collection_states_provider_check"
        ),
        CheckConstraint(
            f"last_attempt_outcome IS NULL OR {in_list('last_attempt_outcome', RECORDED_OUTCOMES)}",
            name="signal_collection_states_outcome_check",
        ),
        CheckConstraint(
            f"last_failure_code IS NULL OR {in_list('last_failure_code', FAILURE_CODES)}",
            name="signal_collection_states_failure_code_check",
        ),
        CheckConstraint("lease_epoch >= 0", name="signal_collection_states_epoch_check"),
        CheckConstraint(
            "consecutive_failures >= 0", name="signal_collection_states_failures_check"
        ),
        CheckConstraint(
            "(company_site IS NULL) = (identity_observed_at IS NULL)",
            name="signal_collection_states_identity_check",
        ),
        CheckConstraint(
            "company_site IS NULL OR provider = 'first_party'",
            name="signal_collection_states_identity_provider_check",
        ),
    )
