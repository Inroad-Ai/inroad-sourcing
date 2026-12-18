"""The industries Explore covers, as data. Adding one, or opening one, is an
edit here and nothing else. The team approves this list; until then it is a
proposal (10 industries, opened one at a time, climate tech first).

Hint words only choose which companies the sort step reads. They never decide
an industry on their own: "energy drinks" has the word "energy" and is not
climate tech, so the model reads every candidate and code checks its quote."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class SubIndustry:
    slug: str
    name: str


@dataclass(frozen=True)
class Industry:
    slug: str
    name: str
    blurb: str
    sub_industries: tuple[SubIndustry, ...]
    # Lowercase words or phrases matched on word boundaries against a
    # company's industry hint, tags and industries.
    hint_words: tuple[str, ...]
    open: bool = False

    def sub_slugs(self) -> frozenset[str]:
        return frozenset(sub.slug for sub in self.sub_industries)


def _subs(*pairs: tuple[str, str]) -> tuple[SubIndustry, ...]:
    return tuple(SubIndustry(slug, name) for slug, name in pairs)


INDUSTRIES: tuple[Industry, ...] = (
    Industry(
        slug="climate-tech",
        name="Climate tech",
        blurb="Companies cutting emissions, storing energy and adapting to a warmer world.",
        sub_industries=_subs(
            ("energy-storage", "Energy storage"),
            ("clean-power", "Clean power"),
            ("grid-software", "Grid software"),
            ("carbon-removal", "Carbon removal and accounting"),
            ("clean-transport", "Clean transport"),
            ("buildings-efficiency", "Buildings and efficiency"),
            ("circular-materials", "Recycling and materials"),
            ("climate-adaptation", "Climate adaptation"),
        ),
        hint_words=(
            "climate",
            "climate tech",
            "cleantech",
            "clean tech",
            "clean energy",
            "renewable",
            "renewables",
            "solar",
            "wind power",
            "wind energy",
            "energy storage",
            "battery",
            "batteries",
            "hydrogen",
            "geothermal",
            "carbon",
            "decarbonization",
            "emissions",
            "greenhouse",
            "sustainability",
            "sustainable energy",
            "ev charging",
            "electric vehicles",
            "recycling",
            "circular economy",
            "energy efficiency",
            "environmental",
        ),
        open=True,
    ),
    Industry(
        slug="ai-infrastructure",
        name="AI infrastructure",
        blurb="The chips, clouds, data and tools that models are built and run on.",
        sub_industries=_subs(
            ("compute", "Compute and chips"),
            ("model-platforms", "Model platforms"),
            ("data-tooling", "Data and labelling"),
            ("mlops", "Training and deployment tools"),
            ("ai-safety", "Evaluation and safety"),
        ),
        hint_words=(
            "artificial intelligence",
            "machine learning",
            "ai",
            "generative ai",
            "llm",
            "mlops",
            "deep learning",
            "computer vision",
            "data labeling",
            "gpu",
        ),
    ),
    Industry(
        slug="health-tech",
        name="Health tech",
        blurb="Software and devices that change how care is given and paid for.",
        sub_industries=_subs(
            ("digital-care", "Digital care"),
            ("clinical-software", "Clinical software"),
            ("medical-devices", "Medical devices"),
            ("health-payments", "Insurance and payments"),
            ("mental-health", "Mental health"),
        ),
        hint_words=(
            "healthcare",
            "health care",
            "healthtech",
            "digital health",
            "medtech",
            "medical devices",
            "telemedicine",
            "telehealth",
            "health",
            "hospital",
        ),
    ),
    Industry(
        slug="fintech",
        name="Fintech",
        blurb="Payments, lending, banking and the tools behind them.",
        sub_industries=_subs(
            ("payments", "Payments"),
            ("lending", "Lending and credit"),
            ("banking-infra", "Banking infrastructure"),
            ("wealth", "Saving and investing"),
            ("finance-ops", "Finance teams' tools"),
        ),
        hint_words=(
            "fintech",
            "financial technology",
            "payments",
            "banking",
            "neobank",
            "lending",
            "insurtech",
            "wealthtech",
            "financial services",
        ),
    ),
    Industry(
        slug="developer-tools",
        name="Developer tools",
        blurb="What software teams use to write, ship and run code.",
        sub_industries=_subs(
            ("code-and-review", "Writing and reviewing code"),
            ("ci-cd", "Build and release"),
            ("observability", "Monitoring and observability"),
            ("security", "Application security"),
            ("databases", "Databases and backends"),
        ),
        hint_words=(
            "developer tools",
            "devtools",
            "developer",
            "devops",
            "open source",
            "api",
            "infrastructure software",
            "observability",
            "databases",
        ),
    ),
    Industry(
        slug="logistics",
        name="Logistics",
        blurb="Moving and storing goods: freight, warehouses, last mile.",
        sub_industries=_subs(
            ("freight", "Freight"),
            ("warehousing", "Warehouses"),
            ("last-mile", "Last mile delivery"),
            ("supply-chain-software", "Supply chain software"),
        ),
        hint_words=(
            "logistics",
            "supply chain",
            "freight",
            "shipping",
            "warehousing",
            "delivery",
            "fleet",
        ),
    ),
    Industry(
        slug="food-systems",
        name="Food systems",
        blurb="How food is grown, made, moved and wasted.",
        sub_industries=_subs(
            ("agtech", "Farming technology"),
            ("alt-protein", "New proteins"),
            ("food-supply", "Food supply and retail"),
            ("food-waste", "Food waste"),
        ),
        hint_words=(
            "agtech",
            "agriculture",
            "agritech",
            "food tech",
            "foodtech",
            "alternative protein",
            "food waste",
            "farming",
        ),
    ),
    Industry(
        slug="biotech",
        name="Biotech",
        blurb="Biology as a tool: drugs, diagnostics and engineered organisms.",
        sub_industries=_subs(
            ("drug-discovery", "Drug discovery"),
            ("diagnostics", "Diagnostics"),
            ("synthetic-biology", "Synthetic biology"),
            ("lab-tools", "Lab tools"),
        ),
        hint_words=(
            "biotech",
            "biotechnology",
            "life sciences",
            "drug discovery",
            "genomics",
            "synthetic biology",
            "diagnostics",
            "pharmaceutical",
        ),
    ),
    Industry(
        slug="e-commerce",
        name="E-commerce",
        blurb="Selling online, and the tools sellers use.",
        sub_industries=_subs(
            ("storefronts", "Stores and marketplaces"),
            ("commerce-tools", "Tools for sellers"),
            ("checkout", "Checkout and returns"),
        ),
        hint_words=("e-commerce", "ecommerce", "online retail", "marketplace", "d2c"),
    ),
    Industry(
        slug="robotics",
        name="Robotics",
        blurb="Machines that sense and act: factories, warehouses, fields and homes.",
        sub_industries=_subs(
            ("industrial-robots", "Industrial robots"),
            ("autonomy", "Autonomy and drones"),
            ("robot-software", "Robot software"),
        ),
        hint_words=("robotics", "robots", "automation", "drones", "autonomous"),
    ),
)

# Hints that name where a row came from, not what the company does. They are
# never used to pick a candidate.
PROVENANCE_HINTS = re.compile(
    r"horizon (2020|europe)|hiring in |arbetsf|domain$|companies & groups|^b2b$|^b2c$|scian \d+",
    re.IGNORECASE,
)

BY_SLUG = {industry.slug: industry for industry in INDUSTRIES}


def get(slug: str) -> Industry | None:
    return BY_SLUG.get(slug)


def open_industries() -> list[Industry]:
    return [industry for industry in INDUSTRIES if industry.open]


def hint_pattern(industry: Industry) -> str:
    """A Postgres case-insensitive regex for the hint words, on word
    boundaries (\\m and \\M), so "ai" never matches "paint"."""
    words = "|".join(re.escape(word) for word in sorted(industry.hint_words, key=len, reverse=True))
    return rf"\m({words})\M"


def hint_matches(industry: Industry, text: str) -> bool:
    """The same match in Python, for tests and for a row read back."""
    if not text or PROVENANCE_HINTS.search(text):
        return False
    words = "|".join(re.escape(word) for word in industry.hint_words)
    return re.search(rf"\b({words})\b", text, re.IGNORECASE) is not None
