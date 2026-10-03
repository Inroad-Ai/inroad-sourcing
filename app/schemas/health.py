from __future__ import annotations

from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str


class DependencyStatus(BaseModel):
    postgres: bool
    redis: bool


class ReadyResponse(BaseModel):
    status: str
    dependencies: DependencyStatus
