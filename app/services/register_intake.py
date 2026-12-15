"""Shared pieces of the register intake services."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.domain.register_discovery import RegisterEntry

Store = Callable[[list[RegisterEntry]], Awaitable[int]]
Sleep = Callable[[float], Awaitable[None]]

REQUEST_DELAY_SECONDS = 1.0


@dataclass(frozen=True)
class IntakeOutcome:
    requests: int = 0
    failed: int = 0
    found: int = 0
    stored: int = 0
    # True when the run stopped because a platform quota was used up.
    quota_exhausted: bool = False
