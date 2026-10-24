from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class PeoplePageRevision(Base):
    """One observed version of a people page, identified by the hash of its
    extracted people payload. Immutable except its observation window
    (widen-only) and `complete`, which may only become true. Holds no page
    content. Evidence cites the exact revision it was read from."""

    __tablename__ = "people_page_revisions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    page_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.people_pages.id", ondelete="RESTRICT"),
        nullable=False,
    )
    revision_hash: Mapped[str] = mapped_column(Text, nullable=False)
    complete: Mapped[bool] = mapped_column(Boolean, nullable=False)
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("people_page_revisions_page_hash_key", "page_id", "revision_hash", unique=True),
        Index("people_page_revisions_last_observed_idx", "last_observed_at"),
        CheckConstraint(
            "revision_hash ~ '^[0-9a-f]{64}$'", name="people_page_revisions_hash_check"
        ),
        CheckConstraint(
            "first_observed_at <= last_observed_at", name="people_page_revisions_window_check"
        ),
    )
