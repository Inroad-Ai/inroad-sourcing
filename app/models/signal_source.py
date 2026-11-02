from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.signal_batch import SourceFoundVia, SourceRegistryKind
from app.domain.signals import MAX_URL_CHARS
from app.models.base import Base, in_list
from app.models.signal_collection_state import FAILURE_CODES, SIGNAL_PROVIDERS
from app.models.signal_source_item import SHA256_HEX

REGISTRY_KINDS = tuple(kind.value for kind in SourceRegistryKind)
FOUND_VIA = tuple(via.value for via in SourceFoundVia)
FETCH_OUTCOMES = ("ok", *FAILURE_CODES)


class SignalSource(Base):
    """The first-party source registry (DESIGN.md section 6): news feeds and
    listing pages found for a (domain, provider), so the next run can read
    them directly instead of rediscovering. Operational state, not history:
    rows are upserted order-safely inside the fenced batch transaction
    (app/db/signal_ingest.py), never deleted by application code."""

    __tablename__ = "signal_sources"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    domain: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    source_key: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_url: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    site: Mapped[str] = mapped_column(Text, nullable=False)
    found_via: Mapped[str] = mapped_column(Text, nullable=False)  # first way it was found
    first_found_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_found_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_fetch_outcome: Mapped[str | None] = mapped_column(Text, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    # Operator-controlled pause state. Collection readers must explicitly
    # exclude paused rows; discovery upserts intentionally preserve it.
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            in_list("provider", SIGNAL_PROVIDERS), name="signal_sources_provider_check"
        ),
        CheckConstraint(in_list("kind", REGISTRY_KINDS), name="signal_sources_kind_check"),
        CheckConstraint(in_list("found_via", FOUND_VIA), name="signal_sources_found_via_check"),
        CheckConstraint(
            f"last_fetch_outcome IS NULL OR {in_list('last_fetch_outcome', FETCH_OUTCOMES)}",
            name="signal_sources_fetch_outcome_check",
        ),
        CheckConstraint(
            "(last_fetched_at IS NULL) = (last_fetch_outcome IS NULL)",
            name="signal_sources_fetch_pair_check",
        ),
        CheckConstraint(f"source_key ~ {SHA256_HEX}", name="signal_sources_key_check"),
        CheckConstraint(
            f"char_length(normalized_url) <= {MAX_URL_CHARS}",
            name="signal_sources_url_length_check",
        ),
        CheckConstraint("consecutive_failures >= 0", name="signal_sources_failures_check"),
        CheckConstraint("first_found_at <= last_found_at", name="signal_sources_found_check"),
        ForeignKeyConstraint(
            ["domain", "provider"],
            [
                "sourcing.signal_collection_states.domain",
                "sourcing.signal_collection_states.provider",
            ],
            ondelete="RESTRICT",
            name="signal_sources_state_fkey",
        ),
        # Also the lookup index for "this pair's sources".
        UniqueConstraint("domain", "provider", "source_key", name="signal_sources_identity_key"),
    )
