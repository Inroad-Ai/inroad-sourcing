"""URL scope for people collection (PR #8): which URLs may ever be fetched.
Pure - no network, robots policy injected as a predicate. See
docs/people/DESIGN.md sections 6.1 and 9.

The only way to get something the provider (Stage 4) will fetch is a
FetchTarget, and the only way to get a FetchTarget is revalidate(). A
target is always on the one host whose robots.txt this run read (the
current site), over https, port 443, no query, robots-allowed. Nothing an
extractor produces - a profile link, an email, a URL from JSON-LD - is a
FetchTarget or can become one: a profile host is never the current site,
so revalidate() rejects it like any other off-site URL.

Stored records (the people page registry, a research run's stored
discovery) contribute candidate URLs only. Nothing else in them - root,
classification, robots result, status, DNS - is trusted; every URL is
revalidated against this run's current site and robots."""

from __future__ import annotations

import posixpath
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import urlsplit, urlunsplit

from app.discovery import url_normalizer
from app.domain.people_policy import PROBE_PATHS
from app.utils.domain import is_valid_domain, normalize_domain


class CandidateSource(StrEnum):
    """Where a candidate URL came from, in the order sources are tried."""

    REGISTRY = "registry"
    HOMEPAGE_LINK = "homepage_link"
    ONE_HOP_LINK = "one_hop_link"
    STORED_DISCOVERY = "stored_discovery"
    PROBE = "probe"
    # Site establishment, issued only by site_root_target / robots_target
    # (never planned with the candidates above).
    SITE_ROOT = "site_root"
    ROBOTS_TXT = "robots_txt"


_SOURCE_ORDER = {source: index for index, source in enumerate(CandidateSource)}


class ScopeRejection(StrEnum):
    INVALID_URL = "invalid_url"
    NOT_HTTP = "not_http"
    USERINFO = "userinfo"
    PORT = "port"
    OFF_SITE = "off_site"
    SUBDOMAIN = "subdomain"
    QUERY = "query"
    FRAGMENT = "fragment"
    PATH_TRAVERSAL = "path_traversal"
    PATH_TOO_DEEP = "path_too_deep"
    FILE_EXTENSION = "file_extension"
    EXCLUDED_PATH = "excluded_path"
    ROBOTS_DISALLOWED = "robots_disallowed"
    DUPLICATE = "duplicate"


@dataclass(frozen=True)
class PeopleSiteHints:
    """Stored hints (app/db/people_hints.py): the people page registry and a
    recent research run's stored discovery. Only URLs, and only ever as
    candidates for revalidate()."""

    registry_urls: tuple[str, ...] = ()
    stored_root_url: str | None = None
    stored_urls: tuple[str, ...] = ()


@dataclass(frozen=True)
class CurrentSite:
    """The company's site for this run: the domain, and the exact host the
    homepage landed on (the domain or its www variant), whose robots.txt
    was read. Built only by establish_current_site."""

    domain: str
    host: str


def _host_key(host: str) -> str:
    normalized = host.lower().rstrip(".")
    return normalized[4:] if normalized.startswith("www.") else normalized


def establish_current_site(domain: str, landed_url: str) -> CurrentSite | None:
    """The homepage fetch for `domain` landed on `landed_url`. Returns None
    (identity_unavailable) unless it is https on the domain itself or its
    www variant - a homepage redirect to any other host means we do not
    know this is the company's site."""
    normalized = normalize_domain(domain)
    if not is_valid_domain(normalized):
        return None
    try:
        parts = urlsplit(landed_url)
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme.lower() != "https" or parts.username or parts.password:
        return None
    if port not in (None, 443) or _host_key(host) != normalized:
        return None
    return CurrentSite(domain=normalized, host=host)


# Created only here; FetchTarget refuses any other construction.
_ISSUED = object()


@dataclass(frozen=True)
class FetchTarget:
    url: str
    source: CandidateSource
    _issuer: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._issuer is not _ISSUED:
            raise TypeError("a FetchTarget is only issued by app.people.scope.revalidate")


_MAX_DEPTH = 4
_ALLOWED_EXTENSIONS = frozenset({"", ".html", ".htm", ".php", ".aspx"})
_EXCLUDED_SEGMENTS = frozenset(
    {
        "page", "tag", "tags", "author", "authors", "category", "categories", "login",
        "logout", "signin", "sign-in", "signup", "sign-up", "search", "feed", "rss",
        "atom", "wp-admin", "wp-login.php", "cart", "checkout", "account", "admin",
        "cdn-cgi",
    }
)  # fmt: skip
_SUSPICIOUS = ("\\", "%2f", "%5c", "%2e", "%00")


def revalidate(
    raw_url: str,
    *,
    site: CurrentSite,
    source: CandidateSource,
    robots_allows: Callable[[str], bool],
) -> FetchTarget | ScopeRejection:
    """Section 6.1, steps 1-7 (step 8, de-duplication, is plan_targets').
    `robots_allows(path)` is this run's robots.txt for our user agent."""
    text = raw_url.strip()
    lowered = text.lower()
    if not text or any(marker in lowered for marker in _SUSPICIOUS):
        return ScopeRejection.PATH_TRAVERSAL if text else ScopeRejection.INVALID_URL
    if any(char.isspace() or ord(char) < 0x20 for char in text):
        return ScopeRejection.INVALID_URL
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return ScopeRejection.INVALID_URL
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return ScopeRejection.NOT_HTTP
    if "@" in parts.netloc or parts.username or parts.password:
        return ScopeRejection.USERINFO
    if port not in (None, 443) and not (scheme == "http" and port == 80):
        return ScopeRejection.PORT
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return ScopeRejection.INVALID_URL
    if _host_key(host) != _host_key(site.host):
        if host.endswith("." + site.domain):
            return ScopeRejection.SUBDOMAIN
        return ScopeRejection.OFF_SITE
    if parts.query:
        return ScopeRejection.QUERY
    if parts.fragment or text.endswith("#"):
        return ScopeRejection.FRAGMENT

    path = parts.path or "/"
    segments = [segment for segment in path.split("/") if segment]
    if any(segment in (".", "..") for segment in segments):
        return ScopeRejection.PATH_TRAVERSAL
    if len(segments) > _MAX_DEPTH:
        return ScopeRejection.PATH_TOO_DEEP
    if segments and posixpath.splitext(segments[-1].lower())[1] not in _ALLOWED_EXTENSIONS:
        return ScopeRejection.FILE_EXTENSION
    if any(segment.lower() in _EXCLUDED_SEGMENTS for segment in segments):
        return ScopeRejection.EXCLUDED_PATH

    # Same site: always the exact host whose robots.txt was read, over https.
    url = url_normalizer.normalize(urlunsplit(("https", site.host, path, "", "")))
    normalized_path = urlsplit(url).path or "/"
    if not robots_allows(normalized_path):
        return ScopeRejection.ROBOTS_DISALLOWED
    return FetchTarget(url=url, source=source, _issuer=_ISSUED)


def _site_host(domain: str, host: str) -> str | None:
    normalized = normalize_domain(domain)
    host = host.lower().rstrip(".")
    if not is_valid_domain(normalized) or _host_key(host) != normalized:
        return None
    return host


def site_root_target(domain: str, host: str) -> FetchTarget | None:
    """The homepage of the domain or its www variant - nothing else."""
    site_host = _site_host(domain, host)
    if site_host is None:
        return None
    return FetchTarget(
        url=f"https://{site_host}/", source=CandidateSource.SITE_ROOT, _issuer=_ISSUED
    )


def robots_target(domain: str, host: str) -> FetchTarget | None:
    """robots.txt of the domain or its www variant - nothing else."""
    site_host = _site_host(domain, host)
    if site_host is None:
        return None
    return FetchTarget(
        url=f"https://{site_host}/robots.txt", source=CandidateSource.ROBOTS_TXT, _issuer=_ISSUED
    )


@dataclass(frozen=True)
class TargetPlan:
    targets: tuple[FetchTarget, ...]
    rejections: dict[ScopeRejection, int]


def plan_targets(
    candidates: Iterable[tuple[str, CandidateSource]],
    *,
    site: CurrentSite,
    robots_allows: Callable[[str], bool],
    max_targets: int,
) -> TargetPlan:
    """Revalidate candidates in source order (stable within a source), drop
    duplicates by normalized URL, stop at max_targets. Rejections are
    counted by reason only - never logged with the URL."""
    ordered = sorted(candidates, key=lambda item: _SOURCE_ORDER[item[1]])
    targets: list[FetchTarget] = []
    seen: set[str] = set()
    rejections: dict[ScopeRejection, int] = {}
    for raw_url, source in ordered:
        if len(targets) >= max_targets:
            break
        result = revalidate(raw_url, site=site, source=source, robots_allows=robots_allows)
        if isinstance(result, ScopeRejection):
            rejections[result] = rejections.get(result, 0) + 1
            continue
        if result.url in seen:
            rejections[ScopeRejection.DUPLICATE] = rejections.get(ScopeRejection.DUPLICATE, 0) + 1
            continue
        seen.add(result.url)
        targets.append(result)
    return TargetPlan(targets=tuple(targets), rejections=rejections)


def probe_candidates(site: CurrentSite, *, max_probes: int) -> list[tuple[str, CandidateSource]]:
    return [
        (f"https://{site.host}{path}", CandidateSource.PROBE) for path in PROBE_PATHS[:max_probes]
    ]


def reusable_discovery_urls(
    stored_root_url: str, urls: Iterable[str], *, site: CurrentSite
) -> tuple[str, ...] | None:
    """A stored research discovery is used only if its root is this run's
    current site; otherwise the whole record is discarded (None). Even then
    its URLs are only candidates - each still goes through revalidate()."""
    try:
        stored_host = (urlsplit(stored_root_url).hostname or "").lower()
    except ValueError:
        return None
    if not stored_host or _host_key(stored_host) != _host_key(site.host):
        return None
    return tuple(urls)
