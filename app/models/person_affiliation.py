from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.people import AffiliationKind
from app.models.base import Base, in_list

AFFILIATION_KINDS = tuple(kind.value for kind in AffiliationKind)


class PersonAffiliation(Base):
    """A domain lists this person as `kind`. One per (person, kind): a
    CEO who also sits on the board has two. Listing status is derived at
    read time, never stored."""

    __tablename__ = "person_affiliations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    person_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.persons.id", ondelete="RESTRICT"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("person_affiliations_person_kind_key", "person_id", "kind", unique=True),
        Index("person_affiliations_last_observed_idx", "last_observed_at"),
        CheckConstraint(in_list("kind", AFFILIATION_KINDS), name="person_affiliations_kind_check"),
        CheckConstraint(
            "first_observed_at <= last_observed_at", name="person_affiliations_window_check"
        ),
    )
