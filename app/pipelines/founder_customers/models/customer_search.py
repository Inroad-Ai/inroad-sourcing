from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, in_list

CUSTOMER_SEARCH_STATUSES = ("pending", "running", "completed", "failed")


class CustomerSearch(Base):
    """One founder's customer search and its result. Same ownership and claim
    model as company_discovery_runs. `brief` is the product and who it is for,
    sent by inroad-api without any user id; `result` holds competitors and
    customers, all public data."""

    __tablename__ = "customer_searches"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    caller_service: Mapped[str] = mapped_column(Text, nullable=False)
    request_id: Mapped[str] = mapped_column(Text, nullable=False)
    brief: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    claim_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # The search plan the first stage wrote (schemas/customer_search_plan.py).
    plan: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            in_list("status", CUSTOMER_SEARCH_STATUSES), name="customer_searches_status_check"
        ),
        CheckConstraint(
            "status <> 'running' OR claim_expires_at IS NOT NULL",
            name="customer_searches_running_lease_check",
        ),
        CheckConstraint(
            "caller_service ~ '^[a-z][a-z0-9-]{0,62}$'",
            name="customer_searches_caller_service_check",
        ),
        UniqueConstraint(
            "caller_service", "request_id", name="customer_searches_caller_request_id_key"
        ),
        Index(
            "customer_searches_live_idx",
            "status",
            "claim_expires_at",
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
    )
