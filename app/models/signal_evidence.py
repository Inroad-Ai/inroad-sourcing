from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.signals import MAX_EXCERPT_CHARS, MAX_MATCHED_RULE_CHARS, EvidenceKind
from app.models.base import Base, in_list
from app.models.signal_source_item import SHA256_HEX

EVIDENCE_KINDS = tuple(kind.value for kind in EvidenceKind)


class SignalEvidence(Base):
    """One excerpt from one revision supporting one signal. Immutable: a
    trigger allows only purging the excerpt text (excerpt -> NULL with
    excerpt_purged_at set, keeping its hash) and the attempt FK's SET NULL.
    The two composite FKs make "the revision belongs to the signal's own
    source item" a database property."""

    __tablename__ = "signal_evidence"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    signal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_item_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    excerpt_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    matched_rule: Mapped[str] = mapped_column(Text, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.signal_provider_attempts.id", ondelete="SET NULL"),
        nullable=True,
    )
    excerpt_purged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(in_list("kind", EVIDENCE_KINDS), name="signal_evidence_kind_check"),
        CheckConstraint(
            f"excerpt IS NULL OR char_length(excerpt) BETWEEN 1 AND {MAX_EXCERPT_CHARS}",
            name="signal_evidence_excerpt_length_check",
        ),
        CheckConstraint(
            "(excerpt IS NULL) = (excerpt_purged_at IS NOT NULL)",
            name="signal_evidence_purge_check",
        ),
        CheckConstraint(f"excerpt_sha256 ~ {SHA256_HEX}", name="signal_evidence_sha_check"),
        CheckConstraint(
            f"char_length(matched_rule) BETWEEN 1 AND {MAX_MATCHED_RULE_CHARS}",
            name="signal_evidence_matched_rule_check",
        ),
        ForeignKeyConstraint(
            ["signal_id", "source_item_id"],
            ["sourcing.company_signals.id", "sourcing.company_signals.source_item_id"],
            ondelete="RESTRICT",
            name="signal_evidence_signal_fkey",
        ),
        ForeignKeyConstraint(
            ["revision_id", "source_item_id"],
            [
                "sourcing.signal_source_revisions.id",
                "sourcing.signal_source_revisions.source_item_id",
            ],
            ondelete="RESTRICT",
            name="signal_evidence_revision_fkey",
        ),
        UniqueConstraint(
            "signal_id", "revision_id", "excerpt_sha256", name="signal_evidence_identity_key"
        ),
    )
