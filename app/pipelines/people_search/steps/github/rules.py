"""What code keeps of a GitHub user, and the search words for a plan."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

from app.pipelines.people_search.schemas.plan import SearchPlan
from app.pipelines.people_search.schemas.search import FoundPerson, PersonLinks, PersonSource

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
    parts = [term]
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


def to_person(
    body: bytes, *, seen_at: datetime, max_quote_chars: int, now: datetime | None = None
) -> tuple[FoundPerson | None, str | None]:
    """The person, or the reason they are dropped."""
    try:
        user = json.loads(body)
    except ValueError:
        return None, "github_unreadable"
    if not isinstance(user, dict):
        return None, "github_unreadable"
    name = _text(user.get("name"), 120)
    if not name:
        return None, "github_no_name"
    followers = user.get("followers")
    if not isinstance(followers, int) or followers < MIN_FOLLOWERS:
        return None, "github_few_followers"
    try:
        updated = datetime.fromisoformat(str(user.get("updated_at")).replace("Z", "+00:00"))
    except ValueError:
        return None, "github_inactive"
    if updated < (now or datetime.now(UTC)) - timedelta(days=ACTIVE_DAYS):
        return None, "github_inactive"
    profile = user.get("html_url")
    if not isinstance(profile, str) or not profile.startswith("https://github.com/"):
        return None, "github_unreadable"
    company = (_text(user.get("company"), 120) or "").lstrip("@").strip() or None
    bio = _text(user.get("bio"), max_quote_chars) or ""
    # The profile as GitHub shows it: the name, then the bio.
    quote = f"{name}. {bio}".strip()[:max_quote_chars].rstrip(". ") or name
    email = _text(user.get("email"), 200)
    if email and "noreply" in email.lower():
        email = None
    return (
        FoundPerson(
            name=name,
            org=company,
            place=_text(user.get("location"), 120),
            email=email,
            links=PersonLinks(website=_website(_text(user.get("blog"), 300)), github=profile),
            sources=[PersonSource(url=profile, kind="github", quote=quote, seen_at=seen_at)],
            found_by=["github"],
        ),
        None,
    )
