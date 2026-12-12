from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel


class CompanyProfile(BaseModel):
    domain: str
    name: str | None
    description: str | None
    site_url: str
    read_at: datetime
