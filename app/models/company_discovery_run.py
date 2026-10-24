from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, in_list

DISCOVERY_RUN_STATUSES = ("pending", "running", "completed", "failed")


class CompanyDiscoveryRun(Base):
    """One public company-discovery request and its result. Same ownership
    and claim model as research_runs: owned by the verified A-03 caller,
    idempotent per (caller_service, request_id), fenced by `attempt` and a
    database-clock lease. `request` holds only the structured, non-sensitive
    criteria; `result` the candidates (public data) and provider usage."""

    __tablename__ = "company_discovery_runs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    caller_service: Mapped[str] = mapped_column(Text, nullable=False)
    request_id: Mapped[str] = mapped_column(Text, nullable=False)
    request: Mapped[dict] = mapped_column(JSONB, nullable=False)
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
            in_list("status", DISCOVERY_RUN_STATUSES), name="company_discovery_runs_status_check"
        ),
        CheckConstraint(
            "status <> 'running' OR claim_expires_at IS NOT NULL",
            name="company_discovery_runs_running_lease_check",
        ),
        CheckConstraint(
            "caller_service ~ '^[a-z][a-z0-9-]{0,62}$'",
            name="company_discovery_runs_caller_service_check",
        ),
        UniqueConstraint(
            "caller_service", "request_id", name="company_discovery_runs_caller_request_id_key"
        ),
        Index(
            "company_discovery_runs_live_idx",
            "status",
            "claim_expires_at",
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
    )
