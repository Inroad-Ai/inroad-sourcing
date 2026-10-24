from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class PersonListingAbsence(Base):
    """A complete revision of a page that once listed the person did not
    list them. Append-only. Its time is the revision's observation window,
    so a re-observed revision moves it later, never a write time. Listing
    status is derived from these and the sightings (app/domain/people_listing)."""

    __tablename__ = "person_listing_absences"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    person_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.persons.id", ondelete="RESTRICT"),
        nullable=False,
    )
    revision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.people_page_revisions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index(
            "person_listing_absences_person_revision_key", "person_id", "revision_id", unique=True
        ),
        Index("person_listing_absences_revision_idx", "revision_id"),
    )
