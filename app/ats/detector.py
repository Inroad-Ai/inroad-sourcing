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

# iCIMS portals live on `<label>.icims.com` (careers-acme, jobs-acme, acme...);
# these labels are iCIMS's own sites, never a company portal.
ICIMS_HOST_SUFFIX = ".icims.com"
_ICIMS_RESERVED = _RESERVED_SUBDOMAINS | frozenset(
    {
        "community",
        "developer-community",
        "developer-community-stg",
        "developer",
        "care",
        "info",
        "marketplace",
        "login",
        "cdn",
        "status",
        "media",
    }
)
_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

# Workday boards: https://<tenant>.<shard>.myworkdayjobs.com/[<locale>/]<site>[/job/...]
# The board needs all three parts, so the ref's `region` is the data-center
# shard ("wd5") and its token is "<tenant>/<site>". Both are validated here
# and again by the adapter before any request is built.
WORKDAY_HOST_SUFFIX = ".myworkdayjobs.com"
# The same boards are also served from a shared per-shard host:
#   https://<shard>.myworkdaysite.com/[<locale>/]recruiting/<tenant>/<site>[/job/...]
# Verified live (2026-11-05: NVIDIA, Adobe, Salesforce, Sysco) to return the
# identical listing, so such a link maps to the very same board ref, and the
# adapter keeps reading the tenant's own myworkdayjobs.com host.
WORKDAY_SITE_HOST_SUFFIX = ".myworkdaysite.com"
_WORKDAY_SHARD = re.compile(r"^wd[0-9]{1,3}$")
_WORKDAY_SITE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
_LOCALE = re.compile(r"^[a-z]{2}(?:-[A-Za-z]{2,4})?$")
# Path segments that are Workday's own routes, never a site name.
_WORKDAY_RESERVED_SITES = frozenset({"wday", "job", "jobs", "login", "apply", "details"})


def is_valid_token(token: str) -> bool:
    return bool(_TOKEN.match(token)) and token.lower() not in _RESERVED_TOKENS


def is_valid_workday_shard(shard: str) -> bool:
    return bool(_WORKDAY_SHARD.match(shard))


def split_workday_token(token: str) -> tuple[str, str] | None:
    """(tenant, site) from a Workday board token, or None if either part is
    not strictly valid."""
    tenant, sep, site = token.partition("/")
    if not sep or not _HOST_LABEL.match(tenant) or not _WORKDAY_SITE.match(site):
        return None
    if site.lower() in _WORKDAY_RESERVED_SITES or _LOCALE.match(site):
        return None
    return tenant, site


def is_valid_icims_label(label: str) -> bool:
    return bool(_HOST_LABEL.match(label)) and label not in _ICIMS_RESERVED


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

    hostname = parts.hostname or ""
    if hostname.endswith(WORKDAY_HOST_SUFFIX):
        return _workday_ref(hostname, parts.path)
    if hostname.endswith(WORKDAY_SITE_HOST_SUFFIX):
        return _workday_site_ref(hostname, parts.path)
    if hostname.endswith(ICIMS_HOST_SUFFIX):
        label = hostname[: -len(ICIMS_HOST_SUFFIX)]
        if "." in label or not is_valid_icims_label(label):
            return None
        return BoardRef(provider=JobProvider.ICIMS, token=label, region=GLOBAL_REGION)

    match = _HOSTS.get(hostname)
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


def _workday_ref(hostname: str, path: str) -> BoardRef | None:
    labels = hostname[: -len(WORKDAY_HOST_SUFFIX)].split(".")
    if len(labels) != 2:
        return None
    tenant, shard = labels
    if not is_valid_workday_shard(shard):
        return None
    segments = [segment for segment in path.split("/") if segment]
    if segments[:2] == ["wday", "cxs"]:
        # The listing API itself: /wday/cxs/<tenant>/<site>/jobs
        if len(segments) < 4 or segments[2] != tenant:
            return None
        site = segments[3]
    else:
        if segments and _LOCALE.match(segments[0]):
            segments = segments[1:]
        if not segments:
            return None
        site = segments[0]
    token = f"{tenant}/{site}"
    if split_workday_token(token) is None:
        return None
    return BoardRef(provider=JobProvider.WORKDAY, token=token, region=shard)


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


def _workday_site_ref(hostname: str, path: str) -> BoardRef | None:
    shard = hostname[: -len(WORKDAY_SITE_HOST_SUFFIX)]
    if not is_valid_workday_shard(shard):
        return None
    segments = [segment for segment in path.split("/") if segment]
    if segments and _LOCALE.match(segments[0]):
        segments = segments[1:]
    # /recruiting/<tenant>/<site>/... (the career site) or the listing API
    # /wday/cxs/<tenant>/<site>/jobs on the same host.
    if segments[:1] == ["recruiting"]:
        rest = segments[1:]
    elif segments[:2] == ["wday", "cxs"]:
        rest = segments[2:]
    else:
        return None
    if len(rest) < 2:
        return None
    # A host label is case-insensitive, so the tenant is folded to match the
    # myworkdayjobs.com form (whose hostname urlsplit already lowercases);
    # the site keeps its case, as everywhere else.
    token = f"{rest[0].lower()}/{rest[1]}"
    if split_workday_token(token) is None:
        return None
    return BoardRef(provider=JobProvider.WORKDAY, token=token, region=shard)
