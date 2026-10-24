from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Integer, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.people import PeopleProvider
from app.domain.people_outcomes import PeopleFailureCode, PeopleProviderOutcome
from app.models.base import Base, in_list

PEOPLE_PROVIDERS = tuple(provider.value for provider in PeopleProvider)
RECORDED_OUTCOMES = tuple(
    outcome.value
    for outcome in PeopleProviderOutcome
    if outcome not in (PeopleProviderOutcome.DISABLED, PeopleProviderOutcome.SKIPPED)
)
FAILURE_CODES = tuple(code.value for code in PeopleFailureCode)


class PeopleCollectionState(Base):
    """One row per (domain, provider): the collection lease, its fencing
    token (`lease_epoch`) and the last attempt. Every people batch locks this
    row first (app/db/people_lease.py), the PR #7 pattern."""

    __tablename__ = "people_collection_states"

    domain: Mapped[str] = mapped_column(Text, primary_key=True)
    provider: Mapped[str] = mapped_column(Text, primary_key=True)
    lease_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sourcing.people_runs.id", ondelete="SET NULL")
    )
    lease_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_attempt_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sourcing.people_runs.id", ondelete="SET NULL")
    )
    last_attempt_outcome: Mapped[str | None] = mapped_column(Text)
    last_failure_code: Mapped[str | None] = mapped_column(Text)
    last_usable_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_complete_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            in_list("provider", PEOPLE_PROVIDERS), name="people_collection_states_provider_check"
        ),
        CheckConstraint(
            f"last_attempt_outcome IS NULL OR {in_list('last_attempt_outcome', RECORDED_OUTCOMES)}",
            name="people_collection_states_outcome_check",
        ),
        CheckConstraint(
            f"last_failure_code IS NULL OR {in_list('last_failure_code', FAILURE_CODES)}",
            name="people_collection_states_failure_code_check",
        ),
        CheckConstraint("lease_epoch >= 0", name="people_collection_states_epoch_check"),
        CheckConstraint(
            "consecutive_failures >= 0", name="people_collection_states_failures_check"
        ),
        CheckConstraint(
            "char_length(domain) BETWEEN 1 AND 253", name="people_collection_states_domain_check"
        ),
    )
