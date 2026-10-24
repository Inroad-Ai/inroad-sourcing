from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.people import MAX_DISPLAY_NAME_CHARS
from app.models.base import Base


class Person(Base):
    """A domain-scoped identity: one name as listed by one domain (DESIGN.md
    section 7). No title, contact or affiliation kind lives here - those are
    separate rows. `name_key` is the sha256 key of the normalized name; the
    display name follows the newest observation. Never merged across
    domains."""

    __tablename__ = "persons"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    domain: Mapped[str] = mapped_column(Text, nullable=False)
    name_key: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("persons_domain_name_key", "domain", "name_key", unique=True),
        # Target of contact_channels' composite FK: a person channel is
        # always on its person's own domain.
        UniqueConstraint("id", "domain", name="persons_id_domain_key"),
        Index("persons_name_key_idx", "name_key"),
        Index("persons_last_observed_idx", "last_observed_at"),
        CheckConstraint("char_length(domain) BETWEEN 1 AND 253", name="persons_domain_check"),
        CheckConstraint("name_key ~ '^[0-9a-f]{64}$'", name="persons_name_key_check"),
        CheckConstraint(
            f"char_length(display_name) BETWEEN 1 AND {MAX_DISPLAY_NAME_CHARS}",
            name="persons_display_name_check",
        ),
        CheckConstraint("first_observed_at <= last_observed_at", name="persons_window_check"),
    )
