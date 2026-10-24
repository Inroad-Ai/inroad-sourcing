from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, in_list
from app.models.people_collection_state import FAILURE_CODES, PEOPLE_PROVIDERS, RECORDED_OUTCOMES

# `stats` is PeopleProviderStats: integer counters plus `limits_hit`, a list
# of failure codes. The CHECK makes that the only shape it can hold, so no
# name, title, address or URL can ever be written here.
STATS_SHAPE_CHECK = (
    "jsonb_typeof(stats) = 'object' "
    "AND NOT jsonb_path_exists(stats - 'limits_hit', '$.* ? (@.type() != \"number\")') "
    "AND jsonb_typeof(COALESCE(stats -> 'limits_hit', '[]'::jsonb)) = 'array' "
    "AND NOT jsonb_path_exists(COALESCE(stats -> 'limits_hit', '[]'::jsonb), "
    '\'strict $[*] ? (@.type() != "string" || !(@ like_regex "^[a-z_]{1,40}$"))\')'
)


class PeopleProviderAttempt(Base):
    """Append-only audit of each applied provider attempt, and the batch
    idempotency key: one row per (run, provider, lease epoch)."""

    __tablename__ = "people_provider_attempts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    people_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sourcing.people_runs.id", ondelete="SET NULL")
    )
    domain: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    lease_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    failure_code: Mapped[str | None] = mapped_column(Text)
    stats: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'"))
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index(
            "people_provider_attempts_run_provider_epoch_key",
            "people_run_id",
            "provider",
            "lease_epoch",
            unique=True,
        ),
        Index("people_provider_attempts_state_idx", "domain", "provider"),
        Index("people_provider_attempts_recorded_idx", "recorded_at"),
        ForeignKeyConstraint(
            ["domain", "provider"],
            [
                "sourcing.people_collection_states.domain",
                "sourcing.people_collection_states.provider",
            ],
            ondelete="RESTRICT",
            name="people_provider_attempts_state_fkey",
        ),
        CheckConstraint(
            in_list("provider", PEOPLE_PROVIDERS), name="people_provider_attempts_provider_check"
        ),
        CheckConstraint(
            in_list("outcome", RECORDED_OUTCOMES), name="people_provider_attempts_outcome_check"
        ),
        CheckConstraint(
            f"failure_code IS NULL OR {in_list('failure_code', FAILURE_CODES)}",
            name="people_provider_attempts_failure_code_check",
        ),
        CheckConstraint(
            "(outcome IN ('failed', 'partial')) = (failure_code IS NOT NULL)",
            name="people_provider_attempts_failure_pair_check",
        ),
        CheckConstraint(STATS_SHAPE_CHECK, name="people_provider_attempts_stats_check"),
    )
