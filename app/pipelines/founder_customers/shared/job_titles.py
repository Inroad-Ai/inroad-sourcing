"""Job titles and technologies, in the words a founder's search needs. Pure.
Used by the plan (to drop what shows no need) and by job boards (to say
truthfully how a posting matches)."""

from __future__ import annotations

import re

# Jobs almost every company has: hiring for one shows no need for this
# product. Matched after dropping a seniority word ("Senior Software Engineer").
GENERAL_ROLES = frozenset(
    {
        "software engineer",
        "software developer",
        "developer",
        "engineer",
        "web developer",
        "full stack developer",
        "full stack engineer",
        "frontend developer",
        "frontend engineer",
        "backend developer",
        "backend engineer",
        "product manager",
        "project manager",
        "program manager",
        "manager",
        "sales manager",
        "sales representative",
        "account executive",
        "account manager",
        "marketing manager",
        "customer success manager",
        "customer support",
        "operations manager",
        "office manager",
        "hr manager",
        "recruiter",
        "accountant",
        "designer",
        "business analyst",
        "administrative assistant",
        "intern",
    }
)
_SENIORITY = frozenset({"senior", "junior", "lead", "staff", "principal", "associate", "sr", "jr"})

# Words that say how senior or what kind of worker, not what the work is about.
_KIND_WORDS = frozenset(
    {
        "engineer", "engineering", "developer", "development", "software", "manager", "management",
        "senior", "junior", "lead", "staff", "principal", "associate", "head", "director", "chief",
        "officer", "vp", "president", "specialist", "analyst", "intern", "consultant", "team",
        "of", "and", "the", "for", "sr", "jr", "ii", "iii", "i",
    }
)  # fmt: skip
_WORD = re.compile(r"[a-z0-9]+")
_STEM = 5


def is_general_role(title: str) -> bool:
    words = [w for w in title.lower().replace("-", " ").split() if w not in _SENIORITY]
    return " ".join(words) in GENERAL_ROLES


def topic_stems(title: str) -> set[str]:
    """What the job is about: its words without rank and worker words."""
    return {
        w[:_STEM] for w in _WORD.findall(title.casefold()) if w not in _KIND_WORDS and len(w) > 1
    }


def shares_topic(title: str, role: str) -> bool:
    """A real word about the work is in both ("Data Engineer", "Data
    Extraction Engineer" share "data"). Rank words never count."""
    return bool(topic_stems(title) & topic_stems(role))


# Languages and tools nearly every software company uses: using one shows
# nothing about a need. Compared without capitals, dots, spaces or dashes.
_GENERAL_TECHNOLOGIES = frozenset(
    {
        "python", "javascript", "typescript", "node", "nodejs", "java", "go", "golang", "rust",
        "c", "cpp", "csharp", "php", "ruby", "sql", "html", "css", "react", "reactjs", "docker",
        "git", "github", "linux", "aws", "api", "apis", "rest", "restapi", "json", "ai", "llm",
        "llms",
    }
)  # fmt: skip


def is_general_technology(term: str) -> bool:
    key = re.sub(r"[\s.\-_]+", "", term.casefold()).replace("+", "p").replace("#", "sharp")
    return key in _GENERAL_TECHNOLOGIES
