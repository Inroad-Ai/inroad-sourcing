from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, in_list

PRODUCT_READ_STATUSES = ("pending", "running", "completed", "failed")


class ProductRead(Base):
    """One read of a founder's own website, to suggest the Your product rows.
    Same claim model as customer_searches. Holds a public website and what it
    says; inroad-api sends no user id."""

    __tablename__ = "product_reads"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    caller_service: Mapped[str] = mapped_column(Text, nullable=False)
    request_id: Mapped[str] = mapped_column(Text, nullable=False)
    website: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    claim_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            in_list("status", PRODUCT_READ_STATUSES), name="product_reads_status_check"
        ),
        CheckConstraint(
            "status <> 'running' OR claim_expires_at IS NOT NULL",
            name="product_reads_running_lease_check",
        ),
        CheckConstraint(
            "caller_service ~ '^[a-z][a-z0-9-]{0,62}$'", name="product_reads_caller_service_check"
        ),
        UniqueConstraint(
            "caller_service", "request_id", name="product_reads_caller_request_id_key"
        ),
        Index(
            "product_reads_live_idx",
            "status",
            "claim_expires_at",
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
    )
