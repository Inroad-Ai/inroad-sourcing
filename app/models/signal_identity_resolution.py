from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.signal_identity import (
    MAX_PROOF_STEPS,
    MAX_RESOLVER_VERSION_CHARS,
    ResolutionMethod,
    ResolutionStatus,
)
from app.models.base import Base, in_list

RESOLUTION_STATUSES = tuple(status.value for status in ResolutionStatus)
RESOLUTION_METHODS = tuple(method.value for method in ResolutionMethod)


class SignalIdentityResolution(Base):
    """One decision about which domain a mention is. Append-only: a trigger
    refuses updates and deletes, and the newest decision for a mention is
    the current one. At most one decision per (mention, decided_at), so a
    replayed decision adds nothing."""

    __tablename__ = "signal_identity_resolutions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    mention_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.signal_mentions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    method: Mapped[str] = mapped_column(Text, nullable=False)
    domain: Mapped[str | None] = mapped_column(Text, nullable=True)
    # [{"kind", "value"}] - what the decision rests on, in order.
    proof: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    resolver_version: Mapped[str] = mapped_column(Text, nullable=False)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            in_list("status", RESOLUTION_STATUSES), name="signal_identity_resolutions_status_check"
        ),
        CheckConstraint(
            in_list("method", RESOLUTION_METHODS), name="signal_identity_resolutions_method_check"
        ),
        CheckConstraint(
            "domain IS NULL OR char_length(domain) BETWEEN 1 AND 253",
            name="signal_identity_resolutions_domain_check",
        ),
        CheckConstraint(
            f"jsonb_typeof(proof) = 'array' AND jsonb_array_length(proof) <= {MAX_PROOF_STEPS}",
            name="signal_identity_resolutions_proof_check",
        ),
        CheckConstraint(
            "status <> 'resolved' OR (domain IS NOT NULL AND jsonb_array_length(proof) > 0)",
            name="signal_identity_resolutions_resolved_check",
        ),
        CheckConstraint(
            f"char_length(resolver_version) BETWEEN 1 AND {MAX_RESOLVER_VERSION_CHARS}",
            name="signal_identity_resolutions_version_check",
        ),
        UniqueConstraint(
            "mention_id", "decided_at", name="signal_identity_resolutions_mention_time_key"
        ),
    )
