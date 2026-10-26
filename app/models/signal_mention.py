from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.signal_identity import MAX_MENTION_LINKS, MAX_MENTION_NAME_CHARS, MentionKind
from app.models.base import Base, in_list

MENTION_KINDS = tuple(kind.value for kind in MentionKind)


class SignalMention(Base):
    """What one revision of a source item names, before anyone decides which
    domain that is. Immutable: a trigger refuses updates and deletes. The
    composite FK pins the revision to the mention's own source item."""

    __tablename__ = "signal_mentions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    source_item_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    mention_key: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    # [{"url", "host", "board_provider", "board_token"}] - inert data, never fetched.
    links: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(in_list("kind", MENTION_KINDS), name="signal_mentions_kind_check"),
        CheckConstraint("mention_key ~ '^[0-9a-f]{32}$'", name="signal_mentions_key_check"),
        CheckConstraint(
            f"char_length(name) BETWEEN 1 AND {MAX_MENTION_NAME_CHARS}",
            name="signal_mentions_name_check",
        ),
        CheckConstraint(
            f"jsonb_typeof(links) = 'array' AND jsonb_array_length(links) <= {MAX_MENTION_LINKS}",
            name="signal_mentions_links_check",
        ),
        ForeignKeyConstraint(
            ["revision_id", "source_item_id"],
            [
                "sourcing.signal_source_revisions.id",
                "sourcing.signal_source_revisions.source_item_id",
            ],
            ondelete="RESTRICT",
            name="signal_mentions_revision_fkey",
        ),
        UniqueConstraint("revision_id", "kind", "mention_key", name="signal_mentions_identity_key"),
        # A source item's mentions across revisions; also serves the FK.
        Index("signal_mentions_source_item_idx", "source_item_id", "mention_key"),
    )
