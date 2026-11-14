from __future__ import annotations

from pydantic import BaseModel


class Backer(BaseModel):
    """An investor that lists the company on its own portfolio page."""

    slug: str
    name: str
    portfolio_url: str


class CompanyBackers(BaseModel):
    domain: str
    backers: list[Backer]


class CompanyBackersResponse(BaseModel):
    items: list[CompanyBackers]
