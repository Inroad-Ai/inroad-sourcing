from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel


class RegisterDiscoveryFeedItem(BaseModel):
    domain: str
    source: str
    company_name: str
    country: str
    discovered_at: datetime


class RegisterDiscoveryFeedResponse(BaseModel):
    items: list[RegisterDiscoveryFeedItem]
    total: int
