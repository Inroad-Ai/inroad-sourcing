"""The industries Explore covers, as data. Adding one, or opening one, is an
edit here and nothing else. The team approves this list; until then it is a
the six of PDF 10, opened one at a time, climate tech first (agreed 15 Dec
2026). An industry opens when it has about 100 companies, 3 real problems
and 45 of 50 checked labels right.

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
            ("carbon-accounting", "Carbon removal and accounting"),
            ("clean-transport", "EV charging and clean transport"),
            ("industrial-decarbonisation", "Industrial decarbonisation"),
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
        blurb="The chips, clouds, data and tools that models are trained, served and checked on.",
        sub_industries=_subs(
            ("model-serving", "Model serving and inference"),
            ("training-compute", "Training compute and chips"),
            ("data-tooling", "Data and labelling"),
            ("evaluation", "Evaluation and safety"),
            ("ml-platforms", "ML platforms and MLOps"),
            ("vector-search", "Vector search and retrieval"),
        ),
        # No company says "AI infrastructure" (counted 15 Dec 2026): these
        # words only pick candidates, the sort step decides.
        hint_words=(
            "artificial intelligence",
            "machine learning",
            "deep learning",
            "generative ai",
            "ai",
            "llm",
            "llms",
            "mlops",
            "gpu",
            "gpus",
            "inference",
            "vector database",
            "data labeling",
            "data labelling",
            "ai infrastructure",
        ),
    ),
    Industry(
        slug="fintech-mena",
        name="Fintech in MENA",
        blurb="Payments, lending and compliance for the Middle East and North Africa.",
        sub_industries=_subs(
            ("payments", "Payments"),
            ("lending", "Lending and credit"),
            ("compliance", "Compliance and identity"),
            ("banking", "Digital banking"),
            ("islamic-finance", "Islamic finance"),
            ("remittances", "Remittances"),
        ),
        # Too few companies in our data (30 hint matches): it needs regional
        # sources before it can open. The sort step must see the region.
        hint_words=(
            "fintech",
            "payments",
            "lending",
            "neobank",
            "digital banking",
            "remittance",
            "remittances",
            "islamic finance",
            "regtech",
            "buy now pay later",
            "bnpl",
        ),
    ),
    Industry(
        slug="developer-tools",
        name="Developer tools",
        blurb="CI, observability, security and the other tools software teams build with.",
        sub_industries=_subs(
            ("ci-cd", "Build, test and deploy"),
            ("observability", "Observability"),
            ("security", "Application security"),
            ("databases", "Databases and data infrastructure"),
            ("apis", "APIs and integrations"),
            ("coding-tools", "Coding tools"),
        ),
        hint_words=(
            "developer tools",
            "developer tool",
            "devtools",
            "devops",
            "developer platform",
            "observability",
            "monitoring",
            "ci/cd",
            "continuous integration",
            "api",
            "apis",
            "sdk",
            "infrastructure as code",
            "application security",
            "devsecops",
            "database",
            "databases",
            "open source",
        ),
    ),
    Industry(
        slug="health-tech",
        name="Health tech",
        blurb="Software and devices for clinics, diagnostics, records and care at home.",
        sub_industries=_subs(
            ("clinic-software", "Clinic and practice software"),
            ("diagnostics", "Diagnostics"),
            ("health-records", "Health records and data"),
            ("remote-care", "Telehealth and remote care"),
            ("digital-therapeutics", "Digital therapeutics"),
            ("medical-devices", "Medical devices"),
        ),
        hint_words=(
            "health tech",
            "healthtech",
            "digital health",
            "healthcare",
            "health care",
            "telehealth",
            "telemedicine",
            "medtech",
            "medical devices",
            "diagnostics",
            "clinic",
            "clinics",
            "ehr",
            "electronic health records",
            "patient",
            "patients",
        ),
    ),
    Industry(
        slug="open-source",
        name="Open source companies",
        blurb="Companies that build their product in the open and sell hosting, support or extras.",
        sub_industries=_subs(
            ("infrastructure", "Infrastructure"),
            ("data", "Data and databases"),
            ("developer", "Developer tools"),
            ("ai", "AI and ML"),
            ("security", "Security"),
            ("apps", "Applications"),
        ),
        # Too few in our data (26 hint matches): it needs GitHub organisations
        # as a source before it can open.
        hint_words=(
            "open source",
            "open-source",
            "open core",
            "commercial open source",
            "oss",
        ),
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
