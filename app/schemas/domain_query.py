from __future__ import annotations

from pydantic import BaseModel


class DomainQueryResponse(BaseModel):
    slug: str
    label: str
    category: str
    filters: dict[str, str | int]
