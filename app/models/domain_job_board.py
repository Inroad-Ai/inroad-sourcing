from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.job_board import BoardDiscoverySource
from app.models.base import Base, in_list

DISCOVERY_SOURCES = tuple(source.value for source in BoardDiscoverySource)


class DomainJobBoard(Base):
    """Durable "this domain's own site linked to this board" association.
    Written only on positive discovery and never deleted because a later
    crawl failed to rediscover the link, so a partial crawl cannot erase a
    valid association. Many boards per domain, many domains per board."""

    __tablename__ = "domain_job_boards"

    domain: Mapped[str] = mapped_column(Text, primary_key=True)
    board_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.job_boards.id", ondelete="CASCADE"),
        primary_key=True,
    )
    first_discovered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_discovered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_discovery_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.research_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Strongest source ever observed, and the page that carried it. The URL
    # is untrusted data kept for audit; it is never fetched.
    discovery_source: Mapped[str] = mapped_column(Text, nullable=False)
    discovered_from_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint(
            in_list("discovery_source", DISCOVERY_SOURCES),
            name="domain_job_boards_discovery_source_check",
        ),
        Index("domain_job_boards_board_id_idx", "board_id"),
    )
