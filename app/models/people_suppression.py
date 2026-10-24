from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.people_suppression import SuppressionKind, SuppressionOrigin
from app.models.base import Base, in_list

SUPPRESSION_KINDS = tuple(kind.value for kind in SuppressionKind)
SUPPRESSION_ORIGINS = tuple(origin.value for origin in SuppressionOrigin)


class PeopleSuppressionRow(Base):
    """The suppression ledger (D18): never collect or serve this again.
    Person, email and profile rows hold only an HMAC and its key version;
    a domain row holds the plaintext company domain. Every row was added by
    exactly one erasure request (D19). Append-only and never purged by
    retention - it is what keeps erased people from being collected again."""

    __tablename__ = "people_suppressions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    key_hmac: Mapped[str | None] = mapped_column(Text)
    key_version: Mapped[int | None] = mapped_column(Integer)
    domain: Mapped[str | None] = mapped_column(Text)
    # Shared by every row suppressing one subject, across key versions: what
    # rekeying and key retirement are checked against.
    subject_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    origin: Mapped[str] = mapped_column(Text, nullable=False)
    erasure_request_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.people_erasure_requests.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index(
            "people_suppressions_hmac_key",
            "kind",
            "key_version",
            "key_hmac",
            unique=True,
            postgresql_where=text("kind <> 'domain'"),
        ),
        Index(
            "people_suppressions_domain_key",
            "domain",
            unique=True,
            postgresql_where=text("kind = 'domain'"),
        ),
        Index("people_suppressions_request_idx", "erasure_request_id"),
        Index("people_suppressions_version_idx", "key_version"),
        CheckConstraint(in_list("kind", SUPPRESSION_KINDS), name="people_suppressions_kind_check"),
        CheckConstraint(
            in_list("origin", SUPPRESSION_ORIGINS), name="people_suppressions_origin_check"
        ),
        CheckConstraint(
            "(kind = 'domain') = (domain IS NOT NULL) "
            "AND (kind = 'domain') = (key_hmac IS NULL) "
            "AND (key_hmac IS NULL) = (key_version IS NULL) "
            "AND (kind = 'domain' OR subject_id IS NOT NULL)",
            name="people_suppressions_shape_check",
        ),
        CheckConstraint(
            "key_hmac IS NULL OR key_hmac ~ '^[0-9a-f]{64}$'",
            name="people_suppressions_hmac_check",
        ),
        CheckConstraint(
            "key_version IS NULL OR key_version > 0", name="people_suppressions_version_check"
        ),
        CheckConstraint(
            "domain IS NULL OR domain ~ '^[a-z0-9.-]{1,253}$'",
            name="people_suppressions_domain_check",
        ),
    )
