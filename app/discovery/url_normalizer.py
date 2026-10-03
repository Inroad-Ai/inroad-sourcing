"""One canonicalization policy for discovery URLs. Conservative on purpose:
query parameters are kept unless they're a known tracking parameter,
because a careers/jobs URL can legitimately depend on one (e.g.
?gh_jid=123)."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

_DEFAULT_PORTS = {"http": 80, "https": 443}

_TRACKING_PARAM_PREFIXES = ("utm_",)
_TRACKING_PARAMS = {
    "gclid",
    "fbclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "ref",
    "ref_src",
    "igshid",
}


def resolve(base_url: str, href: str) -> str:
    return urljoin(base_url, href)


def is_tracking_param(name: str) -> bool:
    lowered = name.lower()
    return lowered in _TRACKING_PARAMS or any(
        lowered.startswith(prefix) for prefix in _TRACKING_PARAM_PREFIXES
    )


def normalize(url: str) -> str:
    """'HTTPS://WWW.Example.com:443/a/b/?utm_source=x&id=1#frag' ->
    'https://www.example.com/a/b?id=1'."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").lower()

    port = parts.port
    netloc = hostname
    if port is not None and port != _DEFAULT_PORTS.get(scheme):
        netloc = f"{hostname}:{port}"

    path = parts.path or "/"
    while "//" in path:
        path = path.replace("//", "/")
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    kept_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not is_tracking_param(k)
    ]
    query = urlencode(kept_query)

    return urlunsplit((scheme, netloc, path, query, ""))
