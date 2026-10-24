from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.people import MAX_PAGE_URL_CHARS
from app.models.base import Base


class PeoplePage(Base):
    """A first-party page that listed people: the registry of where to look
    next time, and the parent that groups revisions for the absence rule.
    Its URL can name a person (/team/jane-doe), so it is personal data by
    linkage and covered by retention and erasure."""

    __tablename__ = "people_pages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    domain: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_url: Mapped[str] = mapped_column(Text, nullable=False)
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("people_pages_domain_url_key", "domain", "normalized_url", unique=True),
        Index("people_pages_last_observed_idx", "last_observed_at"),
        CheckConstraint("char_length(domain) BETWEEN 1 AND 253", name="people_pages_domain_check"),
        CheckConstraint(
            f"char_length(normalized_url) BETWEEN 1 AND {MAX_PAGE_URL_CHARS}",
            name="people_pages_url_check",
        ),
        CheckConstraint("first_observed_at <= last_observed_at", name="people_pages_window_check"),
    )
