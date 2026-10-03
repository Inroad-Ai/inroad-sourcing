"""Same-site/subdomain scope policy using tldextract's registrable-domain
parsing rather than naive hostname.endswith(domain), which is wrong for
multi-part TLDs (co.uk, com.au) and unsafe for lookalike hosts
(evilstripe.com does not end with stripe.com, but notstripe.com.evil.net
would pass a careless suffix check).

suffix_list_urls=() and cache_dir=None pin this to tldextract's bundled
snapshot public suffix list - no runtime network fetch, no cache directory
writes, fully deterministic and offline."""

from __future__ import annotations

from urllib.parse import urlsplit

import tldextract

from app.domain.website_discovery import SiteScope

_extractor = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None)


def registrable_domain(hostname: str) -> str:
    extracted = _extractor(hostname)
    if not extracted.domain or not extracted.suffix:
        return hostname.lower()
    return f"{extracted.domain}.{extracted.suffix}".lower()


def classify_scope(url: str, *, root_hostname: str) -> SiteScope:
    hostname = (urlsplit(url).hostname or "").lower()
    root_hostname = root_hostname.lower()

    if hostname == root_hostname or hostname == f"www.{root_hostname}":
        return SiteScope.ROOT_SITE
    # The root itself might be a www host - treat the bare equivalent the
    # same way.
    if root_hostname.startswith("www.") and hostname == root_hostname[len("www.") :]:
        return SiteScope.ROOT_SITE

    if registrable_domain(hostname) == registrable_domain(root_hostname):
        return SiteScope.SAME_ORGANIZATION_SUBDOMAIN

    return SiteScope.EXTERNAL
