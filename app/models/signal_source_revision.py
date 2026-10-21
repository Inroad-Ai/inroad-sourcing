from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.signals import MAX_TITLE_CHARS, MAX_URL_CHARS, PublishedAtSource
from app.models.base import Base, in_list
from app.models.signal_source_item import SHA256_HEX, SOURCE_KINDS

PUBLISHED_AT_SOURCES = tuple(source.value for source in PublishedAtSource)


class SignalSourceRevision(Base):
    """One observed version of a source item, identified by its content hash.
    Immutable content: a trigger refuses any change except moving the
    observation window (first/last observed) and the attempt FK's SET NULL,
    and refuses deletes. If the same hash is seen again with different
    derived fields (a parser change), the first observation wins - one hash
    is one revision, never two contradictory ones."""

    __tablename__ = "signal_source_revisions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    source_item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.signal_source_items.id", ondelete="RESTRICT"),
        nullable=False,
    )
    revision_hash: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    observed_url: Mapped[str] = mapped_column(Text, nullable=False)  # inert data, never fetched
    title: Mapped[str] = mapped_column(Text, nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_at_source: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    first_attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.signal_provider_attempts.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(in_list("kind", SOURCE_KINDS), name="signal_source_revisions_kind_check"),
        CheckConstraint(f"revision_hash ~ {SHA256_HEX}", name="signal_source_revisions_hash_check"),
        CheckConstraint(
            f"char_length(observed_url) <= {MAX_URL_CHARS}",
            name="signal_source_revisions_url_length_check",
        ),
        CheckConstraint(
            f"char_length(title) BETWEEN 1 AND {MAX_TITLE_CHARS}",
            name="signal_source_revisions_title_check",
        ),
        CheckConstraint(
            "(published_at IS NULL) = (published_at_source IS NULL)",
            name="signal_source_revisions_published_pair_check",
        ),
        CheckConstraint(
            f"published_at_source IS NULL OR "
            f"{in_list('published_at_source', PUBLISHED_AT_SOURCES)}",
            name="signal_source_revisions_published_source_check",
        ),
        CheckConstraint(
            "first_observed_at <= last_observed_at",
            name="signal_source_revisions_observed_check",
        ),
        UniqueConstraint(
            "source_item_id", "revision_hash", name="signal_source_revisions_item_hash_key"
        ),
        # Target of the composite FKs that pin evidence and a signal's head
        # revision to the signal's own source item.
        UniqueConstraint("id", "source_item_id", name="signal_source_revisions_id_item_key"),
    )
