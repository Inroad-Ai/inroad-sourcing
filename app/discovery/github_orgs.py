"""GitHub repository search for company leads. Pure: builds the URL and
headers and parses the JSON body. Only organisations are kept, and only
those whose repo names a homepage that could be a company site."""

from __future__ import annotations

import json
from dataclasses import dataclass
from urllib.parse import urlencode

from app.domain.register_discovery import company_host

GITHUB_API_HOST = "api.github.com"
SEARCH_URL = f"https://{GITHUB_API_HOST}/search/repositories"

SEARCH_QUERIES = (
    "hiring language:python stars:>50",
    "remote jobs language:typescript stars:>50",
    "open source fintech stars:>50",
    "developer tools stars:>100",
)


class GithubParseError(Exception):
    pass


@dataclass(frozen=True)
class GithubOrg:
    org_login: str
    org_name: str | None
    repo_name: str
    stars: int
    language: str | None
    description: str | None
    homepage_url: str | None


def auth_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def build_org_search_url(query: str, page: int, per_page: int = 100) -> str:
    params = {"q": query, "sort": "stars", "order": "desc", "per_page": per_page, "page": page}
    return f"{SEARCH_URL}?{urlencode(params)}"


def extract_homepage(org: GithubOrg) -> str | None:
    """The repo's homepage host when it could be a company site."""
    return company_host(org.homepage_url) if org.homepage_url else None


def parse_repo_search(body: bytes) -> list[GithubOrg]:
    try:
        items = json.loads(body)["items"]
    except (ValueError, KeyError, TypeError) as exc:
        raise GithubParseError("unexpected GitHub search body") from exc
    if not isinstance(items, list):
        raise GithubParseError("unexpected GitHub search body")
    out: list[GithubOrg] = []
    for item in items:
        owner = item.get("owner") if isinstance(item, dict) else None
        if not isinstance(owner, dict) or owner.get("type") != "Organization":
            continue
        login = str(owner.get("login") or "").strip()
        repo = str(item.get("name") or "").strip()
        if not login or not repo:
            continue
        stars = item.get("stargazers_count")
        out.append(
            GithubOrg(
                org_login=login,
                org_name=None,
                repo_name=repo,
                stars=stars if isinstance(stars, int) else 0,
                language=item.get("language"),
                description=(item.get("description") or None),
                homepage_url=(item.get("homepage") or None),
            )
        )
    return out
