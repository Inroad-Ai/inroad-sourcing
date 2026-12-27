"""What code keeps of a GitHub user, and the search words for a plan."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

from app.pipelines.people_search.schemas.plan import SearchPlan
from app.pipelines.people_search.schemas.search import (
    FoundPerson,
    OpenToTalk,
    PersonLinks,
    PersonSource,
)
from app.pipelines.people_search.shared.openness import phrase_start, sentences

API_HOST = "api.github.com"
MIN_FOLLOWERS = 20
ACTIVE_DAYS = 365

# Words GitHub knows as a `language:` qualifier, lower case.
LANGUAGES = frozenset(
    {
        "c",
        "c#",
        "c++",
        "clojure",
        "dart",
        "elixir",
        "erlang",
        "f#",
        "go",
        "golang",
        "haskell",
        "java",
        "javascript",
        "julia",
        "kotlin",
        "lua",
        "nim",
        "ocaml",
        "perl",
        "php",
        "python",
        "r",
        "ruby",
        "rust",
        "scala",
        "solidity",
        "swift",
        "typescript",
        "zig",
    }
)
_ALIASES = {"golang": "go", "js": "javascript", "ts": "typescript"}
_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")


def search_terms(plan: SearchPlan, who: str, limit: int) -> list[str]:
    """Languages first (`language:rust`), else the plan's first topics as words."""
    words = [w.lower() for t in [*plan.topics, *plan.roles, who] for w in t.split()]
    langs = list(dict.fromkeys(_ALIASES.get(w, w) for w in words if w in LANGUAGES))
    if langs:
        return [f"language:{lang}" for lang in langs[:limit]]
    return [f'"{t}"' if " " in t else t for t in plan.topics[:limit]]


def search_url(term: str, place: str | None) -> str:
    parts = [term, "type:user"]
    if place:
        parts.append(f'location:"{place}"' if " " in place else f"location:{place}")
    parts.append(f"followers:>{MIN_FOLLOWERS}")
    return f"https://{API_HOST}/search/users?{urlencode({'q': ' '.join(parts), 'per_page': 30})}"


def user_url(login: str) -> str | None:
    return f"https://{API_HOST}/users/{quote(login)}" if _LOGIN.match(login) else None


def logins(body: bytes) -> list[str]:
    try:
        items = json.loads(body).get("items", [])
    except (ValueError, AttributeError):
        return []
    return [i["login"] for i in items if isinstance(i, dict) and isinstance(i.get("login"), str)]


def _text(value: Any, limit: int = 200) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())[:limit]
    return text or None


def _website(blog: str | None) -> str | None:
    if not blog:
        return None
    url = blog if blog.startswith(("http://", "https://")) else f"https://{blog}"
    return url[:300]


@dataclass(frozen=True)
class Repo:
    name: str
    language: str | None
    description: str | None
    stars: int
    pushed_at: datetime | None


def repos_url(login: str) -> str | None:
    """The user's public repositories, newest push first."""
    if not _LOGIN.match(login):
        return None
    return f"https://{API_HOST}/users/{quote(login)}/repos?sort=pushed&per_page=5"


def _date(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _stars(value: Any) -> int:
    return value if isinstance(value, int) else 0


def parse_repos(body: bytes) -> list[Repo] | None:
    try:
        items = json.loads(body)
    except ValueError:
        return None
    if not isinstance(items, list):
        return None
    return [
        Repo(
            name=str(i.get("name"))[:100],
            language=_text(i.get("language"), 40),
            description=_text(i.get("description"), 300),
            stars=_stars(i.get("stargazers_count")),
            pushed_at=_date(i.get("pushed_at")),
        )
        for i in items
        if isinstance(i, dict) and isinstance(i.get("name"), str) and not i.get("fork")
    ]


def is_active(repos: list[Repo], now: datetime) -> bool:
    pushed = [r.pushed_at for r in repos if r.pushed_at is not None]
    return bool(pushed) and max(pushed) >= now - timedelta(days=ACTIVE_DAYS)


def _repo_line(repo: Repo) -> str:
    stars = f"{repo.stars / 1000:.1f}k" if repo.stars >= 1000 else str(repo.stars)
    details = ", ".join(x for x in (repo.language, f"{stars} stars") if x)
    return f"{repo.name} ({details})"


def profile(body: bytes) -> tuple[dict[str, Any] | None, str | None]:
    """The user as GitHub answers, or why they are dropped before any
    repository is read: no name, few followers, no profile link."""
    try:
        user = json.loads(body)
    except ValueError:
        return None, "github_unreadable"
    if not isinstance(user, dict):
        return None, "github_unreadable"
    if user.get("type", "User") != "User":
        return None, "github_not_a_person"
    if not _text(user.get("name"), 120):
        return None, "github_no_name"
    followers = user.get("followers")
    if not isinstance(followers, int) or followers < MIN_FOLLOWERS:
        return None, "github_few_followers"
    link = user.get("html_url")
    if not isinstance(link, str) or not link.startswith("https://github.com/"):
        return None, "github_unreadable"
    return user, None


def _open_to_talk(bio: str | None, url: str, max_chars: int) -> OpenToTalk | None:
    """A sentence of their own bio saying they are happy to be contacted."""
    for sentence in sentences(bio or ""):
        if phrase_start(sentence, max_chars) is not None:
            return OpenToTalk(quote=sentence, url=url)
    return None


def to_person(
    body: bytes,
    *,
    repos: list[Repo] | None,
    seen_at: datetime,
    max_quote_chars: int,
    max_context_chars: int = 1000,
    now: datetime | None = None,
) -> tuple[FoundPerson | None, str | None]:
    """The person, or the reason they are dropped. Active means a repository
    pushed within ACTIVE_DAYS; a profile edit date says nothing about work."""
    user, reason = profile(body)
    if user is None:
        return None, reason
    if repos is None:
        return None, "github_unreadable"
    if not is_active(repos, now or datetime.now(UTC)):
        return None, "github_inactive"
    name = _text(user.get("name"), 120) or ""
    profile_url = str(user.get("html_url"))
    company = (_text(user.get("company"), 120) or "").lstrip("@").strip() or None
    bio = _text(user.get("bio"), max_quote_chars) or ""
    # The best-known work first: stars say more about a maintainer than order.
    top = sorted(repos, key=lambda r: r.stars, reverse=True)[:3]
    shown = ", ".join(_repo_line(r) for r in top)
    # The profile as GitHub shows it: the name, the bio, then the work.
    quote = " ".join(p for p in (f"{name}.", bio, f"Repositories: {shown}." if shown else "") if p)
    if len(quote) > max_quote_chars:
        quote = quote[: max_quote_chars - 3].rsplit(" ", 1)[0] + "..."
    context = "\n".join(
        [f"Bio: {bio or 'none'}", "Repositories:"]
        + [f"- {_repo_line(r)}: {(r.description or '')[:160]}" for r in top]
    )[:max_context_chars]
    email = _text(user.get("email"), 200)
    if email and "noreply" in email.lower():
        email = None
    return (
        FoundPerson(
            name=name,
            org=company,
            place=_text(user.get("location"), 120),
            email=email,
            context=context,
            open_to_talk=_open_to_talk(
                _text(user.get("bio"), max_context_chars), profile_url, max_quote_chars
            ),
            links=PersonLinks(website=_website(_text(user.get("blog"), 300)), github=profile_url),
            sources=[PersonSource(url=profile_url, kind="github", quote=quote, seen_at=seen_at)],
            found_by=["github"],
        ),
        None,
    )
