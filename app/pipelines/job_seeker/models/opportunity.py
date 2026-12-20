"""The opportunity index: one row per piece of evidence that a company may
hire. Built by projection from the tables sourcing already keeps (open
postings, hiring and funding signals) and by collectors that have no table of
their own. Never read by the research or signal code; no foreign keys into
their tables (a row survives its source's cleanup until it expires)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, in_list
from app.pipelines.job_seeker.core.evidence import EvidenceType, Status, Tier

EVIDENCE_TYPES = tuple(t.value for t in EvidenceType)
TIERS = tuple(t.value for t in Tier)
STATUSES = tuple(s.value for s in Status)


class OpportunityEvidence(Base):
    __tablename__ = "opportunity_evidence"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    domain: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_type: Mapped[str] = mapped_column(Text, nullable=False)
    tier: Mapped[str] = mapped_column(Text, nullable=False)
    # Where it came from ("ats:greenhouse", "signal:hn_hiring") and that
    # source's own id for it (the posting id, the signal id): together the
    # row's identity, so seeing it again updates it.
    source: Mapped[str] = mapped_column(Text, nullable=False)
    external_ref: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    # The page that proves it. Untrusted data kept for the person to open; it
    # is never fetched here.
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The words of the title (or the post) a role is matched against.
    role_tokens: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'")
    )
    # ISO codes this evidence names. Empty means not known, never "anywhere".
    countries: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'")
    )
    locations: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'")
    )
    workplace_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    # When the thing happened (posted, announced); observed_at is when we last
    # saw it; the row stops being shown at fresh_until.
    event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    fresh_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'active'"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        CheckConstraint(in_list("evidence_type", EVIDENCE_TYPES), name="opportunity_type_check"),
        CheckConstraint(in_list("tier", TIERS), name="opportunity_tier_check"),
        CheckConstraint(in_list("status", STATUSES), name="opportunity_status_check"),
        UniqueConstraint("source", "external_ref", name="opportunity_evidence_identity_key"),
        Index("opportunity_evidence_domain_idx", "domain"),
        # What a search reads: active rows, by role words and by country.
        Index(
            "opportunity_evidence_role_tokens_idx",
            "role_tokens",
            postgresql_using="gin",
            postgresql_where=text("status = 'active'"),
        ),
        Index(
            "opportunity_evidence_countries_idx",
            "countries",
            postgresql_using="gin",
            postgresql_where=text("status = 'active'"),
        ),
        Index("opportunity_evidence_status_fresh_idx", "status", "fresh_until"),
    )


class OpportunityIndexProgress(Base):
    """How far each projection has read its source, as a keyset position, so a
    run goes on where the last stopped and a restart repeats nothing."""

    __tablename__ = "opportunity_index_progress"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    position_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    position_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
