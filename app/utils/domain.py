"""Small pure helpers for turning caller input into a storable domain. No
fetching, no crawling - validation and normalization only."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

_STRIP_PREFIX = re.compile(r"^(https?://)?(www\.)?", re.IGNORECASE)
_VALID = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


def normalize_domain(raw: str) -> str:
    """'https://WWW.Stripe.com/pricing?x=1' -> 'stripe.com'."""
    candidate = (raw or "").strip().lower()
    if "://" in candidate:
        candidate = urlsplit(candidate).netloc or candidate
    candidate = _STRIP_PREFIX.sub("", candidate)
    candidate = candidate.split("/")[0].split("?")[0].split("#")[0]
    return candidate.rstrip(".")


def is_valid_domain(domain: str) -> bool:
    return bool(domain) and len(domain) <= 253 and bool(_VALID.match(domain))


# The last label of a public domain is a delegated TLD: letters, or an IDN
# A-label. This alone rules out every IPv4 form, including the ones
# ipaddress refuses but resolvers accept ('127.1', '0x7f.1', '2130706433').
_PUBLIC_TLD = re.compile(r"^([a-z]{2,63}|xn--[a-z0-9-]{1,59})$")
# Names that never belong to a public company: RFC 6761/6762/8375 special
# use, and the private suffixes ICANN reserves or networks use internally.
_NON_PUBLIC_SUFFIXES = (
    "localhost",
    "local",
    "localdomain",
    "internal",
    "intranet",
    "lan",
    "home",
    "corp",
    "private",
    "test",
    "example",
    "invalid",
    "onion",
    "arpa",
)
_DEFAULT_PORTS = {"http": 80, "https": 443}


def research_target(raw: str) -> str | None:
    """The normalized domain a research run may target, or None.

    Stricter than is_valid_domain, which PR8's people and suppression code
    shares: an address literal, a non-public name, credentials, another
    scheme or a non-default port is refused here, before a run exists. No
    DNS lookup - availability is the fetcher's to judge, and its SSRF checks
    still run on every connection and redirect."""
    candidate = (raw or "").strip()
    if not candidate or len(candidate) > 2048 or any(ch.isspace() for ch in candidate):
        return None
    if "://" in candidate:
        try:
            parts = urlsplit(candidate)
            port = parts.port
        except ValueError:
            return None
        scheme = parts.scheme.lower()
        if scheme not in _DEFAULT_PORTS or parts.username is not None or parts.password is not None:
            return None
        if port is not None and port != _DEFAULT_PORTS[scheme]:
            return None
        host = parts.hostname or ""
    else:
        # Bare input: a host and optionally a path. A ':' or '@' before the
        # path is a port, an IPv6 literal or credentials - all refused.
        host = candidate.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if ":" in host or "@" in host or "[" in host:
            return None
    domain = normalize_domain(host)
    if not is_valid_domain(domain):
        return None
    labels = domain.split(".")
    if any(len(label) > 63 for label in labels) or not _PUBLIC_TLD.match(labels[-1]):
        return None
    if labels[-1] in _NON_PUBLIC_SUFFIXES or domain.endswith(".home.arpa"):
        return None
    return domain
