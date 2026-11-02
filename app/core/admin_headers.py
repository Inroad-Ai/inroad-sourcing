from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from fastapi import Header

from app.core.errors import AppError

_REASONS = {
    "support_request",
    "bug_investigation",
    "abuse_or_fraud",
    "data_request",
    "operations",
    "security_incident",
}


@dataclass(frozen=True)
class AdminAttribution:
    actor_id: UUID
    reason: str


async def require_admin_attribution(
    actor: str | None = Header(None, alias="Inroad-Admin-Actor"),
    reason: str | None = Header(None, alias="Inroad-Admin-Reason"),
) -> AdminAttribution:
    try:
        actor_id = UUID(actor or "")
    except ValueError as exc:
        raise AppError(
            "invalid_admin_actor", "A valid admin actor is required.", status_code=422
        ) from exc
    if reason not in _REASONS:
        raise AppError("invalid_admin_reason", "A valid admin reason is required.", status_code=422)
    return AdminAttribution(actor_id=actor_id, reason=reason)
