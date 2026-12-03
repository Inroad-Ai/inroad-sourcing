"""The investors whose own portfolio pages are read (inroad-docs proposals/
investor-portfolios-2026-11-14.md). A reviewed list in code, not a table:
adding one is a change someone reads, with its robots.txt checked first.

Each entry names the page and the reader that understands it:
- `links`: the page's HTML links to other sites, taken from the part of the
  page that holds most of them (the portfolio grid, not the footer);
- `script`: the page's own script bundle carries the list as objects with a
  name and a website (sites built as one JavaScript page)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import StrEnum


class PortfolioReader(StrEnum):
    LINKS = "links"
    SCRIPT = "script"


@dataclass(frozen=True)
class Investor:
    slug: str
    name: str
    portfolio_url: str
    reader: PortfolioReader
    region: str  # where it mostly invests, for coverage reports
    stage: str
    robots_checked_on: date


_CHECKED = date(2026, 11, 14)

# Read in this order; companies are checked for job boards newest-read first,
# so the largest list (Kima, ~1,000 mostly French) goes first and is checked last.
INVESTORS: tuple[Investor, ...] = (
    Investor("kima", "Kima Ventures", "https://www.kimaventures.com/portfolio",
             PortfolioReader.LINKS, "Europe", "pre-seed", _CHECKED),
    Investor("precursor", "Precursor Ventures", "https://precursorvc.com/portfolio",
             PortfolioReader.SCRIPT, "US", "pre-seed", _CHECKED),
    Investor("afore", "Afore Capital", "https://www.afore.vc/portfolio",
             PortfolioReader.LINKS, "US", "pre-seed", _CHECKED),
    Investor("seedcamp", "Seedcamp", "https://seedcamp.com/our-companies/",
             PortfolioReader.LINKS, "Europe", "seed", _CHECKED),
    Investor("pointnine", "Point Nine", "https://www.pointnine.com/companies",
             PortfolioReader.LINKS, "Europe", "seed", _CHECKED),
    Investor("antler", "Antler", "https://www.antler.co/portfolio",
             PortfolioReader.LINKS, "Global", "pre-seed", _CHECKED),
    Investor("sarmayacar", "Sarmayacar", "https://www.sarmayacar.com/portfolio",
             PortfolioReader.LINKS, "Pakistan", "seed", _CHECKED),
    Investor("venturesouq", "VentureSouq", "https://www.venturesouq.com/portfolio",
             PortfolioReader.LINKS, "MENA", "seed", _CHECKED),
)  # fmt: skip

BY_SLUG = {investor.slug: investor for investor in INVESTORS}
