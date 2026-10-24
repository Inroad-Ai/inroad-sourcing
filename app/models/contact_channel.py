from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.people import (
    MAX_EMAIL_CHARS,
    MAX_PROFILE_URL_CHARS,
    ChannelKind,
    ChannelOrigin,
    ChannelSubject,
)
from app.models.base import Base, in_list

CHANNEL_KINDS = tuple(kind.value for kind in ChannelKind)
CHANNEL_SUBJECTS = tuple(subject.value for subject in ChannelSubject)
CHANNEL_ORIGINS = tuple(origin.value for origin in ChannelOrigin)


class ContactChannel(Base):
    """A contact channel exactly as a first-party page published it: a
    person's company-domain email or profile link, or a company role inbox.
    Never verified, never fetched. One owner per (domain, kind, value): a
    value never moves between people, and a person's address is never also
    the company's - the unique key enforces it. A person channel's domain is
    pinned to its person's by a composite foreign key."""

    __tablename__ = "contact_channels"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    domain: Mapped[str] = mapped_column(Text, nullable=False)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    person_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    value_key: Mapped[str] = mapped_column(Text, nullable=False)
    origin: Mapped[str] = mapped_column(Text, nullable=False)
    verification: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'unverified'")
    )
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("contact_channels_owner_key", "domain", "kind", "value_key", unique=True),
        Index("contact_channels_person_idx", "person_id"),
        Index("contact_channels_value_idx", "kind", "value_key"),
        Index("contact_channels_last_observed_idx", "last_observed_at"),
        ForeignKeyConstraint(
            ["person_id", "domain"],
            ["sourcing.persons.id", "sourcing.persons.domain"],
            ondelete="RESTRICT",
            name="contact_channels_person_fkey",
        ),
        CheckConstraint(
            in_list("subject", CHANNEL_SUBJECTS), name="contact_channels_subject_check"
        ),
        CheckConstraint(in_list("kind", CHANNEL_KINDS), name="contact_channels_kind_check"),
        CheckConstraint(in_list("origin", CHANNEL_ORIGINS), name="contact_channels_origin_check"),
        CheckConstraint("verification = 'unverified'", name="contact_channels_unverified_check"),
        CheckConstraint(
            "(subject = 'person') = (person_id IS NOT NULL)",
            name="contact_channels_subject_owner_check",
        ),
        CheckConstraint(
            "kind <> 'profile_link' "
            "OR (subject = 'person' AND origin IN ('page_link', 'page_jsonld'))",
            name="contact_channels_profile_check",
        ),
        CheckConstraint(
            "kind <> 'email' OR origin <> 'page_link'", name="contact_channels_email_origin_check"
        ),
        CheckConstraint(
            f"char_length(value) BETWEEN 1 AND {MAX_PROFILE_URL_CHARS} "
            f"AND char_length(value_key) BETWEEN 1 AND {MAX_PROFILE_URL_CHARS} "
            f"AND (kind <> 'email' OR (char_length(value) <= {MAX_EMAIL_CHARS} "
            f"AND char_length(value_key) <= {MAX_EMAIL_CHARS}))",
            name="contact_channels_length_check",
        ),
        CheckConstraint(
            "char_length(domain) BETWEEN 1 AND 253", name="contact_channels_domain_check"
        ),
        CheckConstraint(
            "first_observed_at <= last_observed_at", name="contact_channels_window_check"
        ),
    )
