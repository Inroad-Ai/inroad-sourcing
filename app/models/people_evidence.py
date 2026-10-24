from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.people import MAX_EXCERPT_CHARS, ExtractionMethod
from app.models.base import Base, in_list

EXTRACTION_METHODS = tuple(method.value for method in ExtractionMethod)


class PeopleEvidence(Base):
    """Why an affiliation, role or channel exists: a short excerpt from the
    exact page revision it was read from. Exactly one target. Immutable;
    deleted only with its target (retention, erasure)."""

    __tablename__ = "people_evidence"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    revision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.people_page_revisions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    affiliation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sourcing.person_affiliations.id", ondelete="RESTRICT")
    )
    role_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sourcing.person_roles.id", ondelete="RESTRICT")
    )
    channel_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sourcing.contact_channels.id", ondelete="RESTRICT")
    )
    method: Mapped[str] = mapped_column(Text, nullable=False)
    extractor_version: Mapped[str] = mapped_column(Text, nullable=False)
    excerpt: Mapped[str] = mapped_column(Text, nullable=False)
    excerpt_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index(
            "people_evidence_affiliation_key",
            "affiliation_id",
            "revision_id",
            "excerpt_sha256",
            unique=True,
            postgresql_where=text("affiliation_id IS NOT NULL"),
        ),
        Index(
            "people_evidence_role_key",
            "role_id",
            "revision_id",
            "excerpt_sha256",
            unique=True,
            postgresql_where=text("role_id IS NOT NULL"),
        ),
        Index(
            "people_evidence_channel_key",
            "channel_id",
            "revision_id",
            "excerpt_sha256",
            unique=True,
            postgresql_where=text("channel_id IS NOT NULL"),
        ),
        Index("people_evidence_revision_idx", "revision_id"),
        CheckConstraint(
            "num_nonnulls(affiliation_id, role_id, channel_id) = 1",
            name="people_evidence_one_target_check",
        ),
        CheckConstraint(in_list("method", EXTRACTION_METHODS), name="people_evidence_method_check"),
        CheckConstraint(
            "char_length(extractor_version) BETWEEN 1 AND 16",
            name="people_evidence_extractor_version_check",
        ),
        CheckConstraint(
            f"char_length(excerpt) BETWEEN 1 AND {MAX_EXCERPT_CHARS}",
            name="people_evidence_excerpt_check",
        ),
        CheckConstraint(
            "excerpt_sha256 ~ '^[0-9a-f]{64}$'", name="people_evidence_excerpt_sha_check"
        ),
    )
