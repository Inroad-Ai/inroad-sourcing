from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.signal_lifecycle import LifecycleEventKind
from app.models.base import Base, in_list
from app.models.company_signal import INVALIDATION_REASONS, LIFECYCLE_STATUSES

EVENT_KINDS = tuple(kind.value for kind in LifecycleEventKind)
ACTORS = ("system", "manual")


class SignalStatusEvent(Base):
    """Append-only lifecycle audit: one row when a signal is created
    (from_status NULL) and one per transition. A trigger refuses updates
    (other than the run FK's SET NULL) and deletes. At most one row per
    (signal, observed_at): the lifecycle rules never make two transitions at
    one instant, so a replay cannot add a second."""

    __tablename__ = "signal_status_events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    signal_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.company_signals.id", ondelete="RESTRICT"),
        nullable=False,
    )
    event_kind: Mapped[str] = mapped_column(Text, nullable=False)
    from_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    to_status: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    signal_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.signal_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(in_list("event_kind", EVENT_KINDS), name="signal_status_events_kind_check"),
        CheckConstraint(
            f"from_status IS NULL OR {in_list('from_status', LIFECYCLE_STATUSES)}",
            name="signal_status_events_from_check",
        ),
        CheckConstraint(
            in_list("to_status", LIFECYCLE_STATUSES), name="signal_status_events_to_check"
        ),
        CheckConstraint(
            f"reason IS NULL OR {in_list('reason', INVALIDATION_REASONS)}",
            name="signal_status_events_reason_check",
        ),
        CheckConstraint(
            "(to_status = 'invalidated') = (reason IS NOT NULL)",
            name="signal_status_events_reason_pair_check",
        ),
        CheckConstraint(in_list("actor", ACTORS), name="signal_status_events_actor_check"),
        CheckConstraint(
            "from_status IS DISTINCT FROM to_status OR reason IS NOT NULL",
            name="signal_status_events_change_check",
        ),
        UniqueConstraint("signal_id", "observed_at", name="signal_status_events_signal_time_key"),
    )
