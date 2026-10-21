from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.signals import MAX_URL_CHARS, SourceKind
from app.models.base import Base, in_list
from app.models.signal_collection_state import SIGNAL_PROVIDERS

SOURCE_KINDS = tuple(kind.value for kind in SourceKind)
SHA256_HEX = "'^[0-9a-f]{64}$'"


class SignalSourceItem(Base):
    """One source item (an article, feed entry or index record), identified
    by (provider, source_key) - source_key is sha256 of the normalized URL
    (app.domain.signals.source_key_for_url). Not tied to a domain: one item
    can concern several companies. Its content lives in immutable
    signal_source_revisions; the columns here are only the order-safe "head"
    (first/last time seen present, which revision was newest, removal)."""

    __tablename__ = "signal_source_items"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    source_key: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_url: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)  # as first observed
    publisher_host: Mapped[str] = mapped_column(Text, nullable=False)
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Last observation in which the item was present (gone responses live in
    # signal_source_absences and never move this).
    last_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    current_revision_hash: Mapped[str] = mapped_column(Text, nullable=False)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            in_list("provider", SIGNAL_PROVIDERS), name="signal_source_items_provider_check"
        ),
        CheckConstraint(in_list("kind", SOURCE_KINDS), name="signal_source_items_kind_check"),
        CheckConstraint(f"source_key ~ {SHA256_HEX}", name="signal_source_items_key_check"),
        CheckConstraint(
            f"current_revision_hash ~ {SHA256_HEX}", name="signal_source_items_revision_check"
        ),
        CheckConstraint(
            f"char_length(normalized_url) <= {MAX_URL_CHARS}",
            name="signal_source_items_url_length_check",
        ),
        CheckConstraint(
            "first_observed_at <= last_observed_at", name="signal_source_items_observed_check"
        ),
        UniqueConstraint(
            "provider", "source_key", name="signal_source_items_provider_source_key_key"
        ),
    )
