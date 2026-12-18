"""Pure counting rules: which job titles are software roles, and the role
words a company's open posts name. No model."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable

from app.discovery.posting_skills import posting_skills
from app.pipelines.industry_explore.db.activity import PostRow

_SOFTWARE = re.compile(
    r"\b(software|developer|devops|sre|site reliability|data (engineer|scientist)|"
    r"machine learning|ml|ai engineer|front[- ]?end|back[- ]?end|full[- ]?stack|"
    r"platform engineer|infrastructure engineer|security engineer|mobile|ios|android|"
    r"firmware|embedded|qa engineer|test automation|cloud engineer)\b",
    re.IGNORECASE,
)
_NOT_SOFTWARE = re.compile(r"\b(sales|account|customer success|recruit)", re.IGNORECASE)
MAX_ROLE_WORDS = 15


def is_software_role(title: str) -> bool:
    return bool(_SOFTWARE.search(title)) and not _NOT_SOFTWARE.search(title)


def role_words(posts: Iterable[PostRow]) -> list[str]:
    """The skills a company's posts name most, then its software titles."""
    skills: Counter[str] = Counter()
    titles: list[str] = []
    for post in posts:
        skills.update(posting_skills(f"{post.title}\n{post.description or ''}"))
        if is_software_role(post.title) and post.title not in titles:
            titles.append(post.title)
    words = [name for name, _ in skills.most_common(MAX_ROLE_WORDS)]
    return (words + titles)[:MAX_ROLE_WORDS]
