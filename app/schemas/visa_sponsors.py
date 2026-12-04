from __future__ import annotations

from pydantic import BaseModel


class VisaSponsorDomainsResponse(BaseModel):
    domains: list[str]
    register: str
