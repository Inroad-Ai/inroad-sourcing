"""Pure URL -> BoardRef detection. Treats every URL as untrusted text: only
an exact, known provider host is recognized, and only a strictly validated
token ever leaves this module. The URL itself is never fetched - callers
build a request to a fixed API host from the token alone."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

from app.domain.job_board import EU_REGION, GLOBAL_REGION, BoardRef, JobProvider

# Starts alphanumeric so "." / ".." can never become a path segment.
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
_RESERVED_TOKENS = frozenset({"embed", "jobs", "job", "j", "api", "static", "assets"})

_HOSTS: dict[str, tuple[JobProvider, str]] = {
    "boards.greenhouse.io": (JobProvider.GREENHOUSE, GLOBAL_REGION),
    "job-boards.greenhouse.io": (JobProvider.GREENHOUSE, GLOBAL_REGION),
    "jobs.lever.co": (JobProvider.LEVER, GLOBAL_REGION),
    "jobs.eu.lever.co": (JobProvider.LEVER, EU_REGION),
    "jobs.ashbyhq.com": (JobProvider.ASHBY, GLOBAL_REGION),
    "jobs.smartrecruiters.com": (JobProvider.SMARTRECRUITERS, GLOBAL_REGION),
    "careers.smartrecruiters.com": (JobProvider.SMARTRECRUITERS, GLOBAL_REGION),
    "apply.workable.com": (JobProvider.WORKABLE, GLOBAL_REGION),
}

# Providers whose board lives on a per-company subdomain. The token is the
# single subdomain label, which cannot widen the host it is used to build.
_SUBDOMAIN_HOSTS: dict[str, tuple[JobProvider, str]] = {
    ".recruitee.com": (JobProvider.RECRUITEE, GLOBAL_REGION),
    ".workable.com": (JobProvider.WORKABLE, GLOBAL_REGION),
}
# Subdomains that are infrastructure or the provider's own apps, never a
# company board token.
_RESERVED_SUBDOMAINS = frozenset(
    {"www", "apply", "jobs", "api", "careers", "help", "support", "docs", "blog", "app"}
)


def is_valid_token(token: str) -> bool:
    return bool(_TOKEN.match(token)) and token.lower() not in _RESERVED_TOKENS


def detect_board(url: str) -> BoardRef | None:
    try:
        parts = urlsplit(url)
    except ValueError:  # e.g. an unbalanced IPv6 bracket: no board, not an error
        return None
    if parts.scheme not in ("http", "https") or parts.username or parts.password:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port not in (None, 80, 443):
        return None

    match = _HOSTS.get(parts.hostname or "")
    if match is not None:
        provider, region = match
        token = _extract_token(provider, parts.path, parts.query)
    else:
        subdomain = _match_subdomain(parts.hostname or "")
        if subdomain is None:
            return None
        provider, region, token = subdomain

    if token is None or not is_valid_token(token):
        return None
    return BoardRef(provider=provider, token=token, region=region)


def _match_subdomain(hostname: str) -> tuple[JobProvider, str, str] | None:
    for suffix, (provider, region) in _SUBDOMAIN_HOSTS.items():
        if hostname.endswith(suffix):
            label = hostname[: -len(suffix)]
            if not label or "." in label or label.lower() in _RESERVED_SUBDOMAINS:
                return None
            return provider, region, label
    return None


def _extract_token(provider: JobProvider, path: str, query: str) -> str | None:
    segments = [segment for segment in path.split("/") if segment]
    if not segments:
        return None
    # Greenhouse's embed form carries the board in the query:
    #   boards.greenhouse.io/embed/job_board?for=<token>
    if provider is JobProvider.GREENHOUSE and segments[0] == "embed":
        values = parse_qs(query).get("for")
        return values[0] if values else None
    return segments[0]
