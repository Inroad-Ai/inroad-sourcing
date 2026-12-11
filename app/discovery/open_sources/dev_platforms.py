"""Package registries, as a feed of software companies that publish code: new
PyPI packages (through ecosyste.ms, which mirrors PyPI's metadata) and the
npm registry's own search. Pure: builds the requests and parses the bodies.

Only the package's own home page counts, and only when it is a company site:
code hosts, docs hosts and free hosting subdomains (vercel.app, github.io,
readthedocs.io...) are dropped, and so are non-commercial endings (.org,
.edu, .gov, .ac.uk...). A lead is one company domain, not one package.

Maintainer and publisher fields (names, emails) are never read or kept: this
feed yields company leads only.

Hugging Face is deliberately absent: its listing APIs name only the account
behind a new model, with no org/user flag and no website, so a lead would
need two more requests per account (see the PR notes)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any
from urllib.parse import urlencode

import tldextract

from app.discovery.open_sources._common import dig, load_json, parse_day, site, text, within
from app.domain.open_sources import OpenSource, OpenSourceParseError, Page, ParsedPage
from app.domain.register_discovery import RegisterEntry

# Bundled public suffix list (no network), private section included so that
# free hosting subdomains (x.vercel.app, x.github.io) are recognised as such.
_psl = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None, include_psl_private_domains=True)

# Registrable domains that host other people's projects or docs.
_SHARED_HOSTS = frozenset(
    {
        "gitlab.com",
        "gitee.com",
        "bitbucket.org",
        "codeberg.org",
        "sourceforge.net",
        "sr.ht",
        "huggingface.co",
        "gitbook.io",
        "readme.io",
        "mintlify.app",
        "google.com",
        "notion.so",
        "npmjs.org",
        "jsdelivr.net",
        "unpkg.com",
        "deno.land",
        "jsr.io",
        "pkg.go.dev",
        "discord.gg",
        "discord.com",
        "t.me",
        "linktr.ee",
        "wixsite.com",
        "wordpress.com",
        "example.com",
        "localhost.com",
    }
)
_NON_COMMERCIAL = frozenset({"org", "edu", "gov", "mil", "int"})


def company_domain(url: Any) -> str | None:
    """The registrable company domain behind a package home page, or None
    when the link is a code host, a shared/free host or non-commercial."""
    host = site(url)
    if not host:
        return None
    parts = _psl(host)
    if parts.is_private or not parts.domain or not parts.suffix:
        return None
    suffix_labels = parts.suffix.split(".")
    if suffix_labels[-1] in _NON_COMMERCIAL or suffix_labels[0] in {"ac", *_NON_COMMERCIAL}:
        return None
    domain = f"{parts.domain}.{parts.suffix}"
    return None if domain in _SHARED_HOSTS else domain


def _label(domain: str) -> str:
    return _psl(domain).domain or domain


# ---------------------------------------------------------------- PyPI (via ecosyste.ms)
# pypi.org's per-package JSON is disallowed by its robots.txt and its RSS
# feeds carry no home page, so new packages come from packages.ecosyste.ms
# (no key, 5000 requests/hour anonymous, data CC BY-SA 4.0): the packages it
# first saw in the last two days, with the home page PyPI publishes. About
# 1,300 new PyPI packages a day.
ECOSYSTEMS_HOST = "packages.ecosyste.ms"
PYPI_URL = f"https://{ECOSYSTEMS_HOST}/api/v1/registries/pypi.org/packages"
PYPI_PAGE_SIZE = 500
PYPI_MAX_PAGES = 8
PYPI_WINDOW_DAYS = 2
# ecosyste.ms sometimes first sees an old package; keep genuinely new ones.
PYPI_FIRST_RELEASE_DAYS = 30


def pypi_pages(today: date) -> list[Page]:
    params = {
        "created_after": f"{today - timedelta(days=PYPI_WINDOW_DAYS)}T00:00:00Z",
        "created_before": f"{today}T00:00:00Z",
        "sort": "created_at",
        "order": "desc",
        "per_page": PYPI_PAGE_SIZE,
    }
    return [
        Page(
            url=f"{PYPI_URL}?" + urlencode({**params, "page": page}),
            query="pypi",
            page_size=PYPI_PAGE_SIZE,
        )
        for page in range(1, PYPI_MAX_PAGES + 1)
    ]


def _topic(classifiers: Any) -> str | None:
    for classifier in classifiers if isinstance(classifiers, list) else []:
        parts = [p.strip() for p in text(classifier).split("::")]
        if len(parts) > 1 and parts[0] == "Topic":
            return parts[-1] or None
    return None


def pypi_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "ecosyste.ms")
    if not isinstance(data, list):
        raise OpenSourceParseError("unexpected ecosyste.ms body")
    leads: dict[str, RegisterEntry] = {}
    for package in data:
        if not isinstance(package, dict):
            continue
        name = text(package.get("name"))
        first_release = package.get("first_release_published_at")
        if not name or not within(parse_day(first_release), today, PYPI_FIRST_RELEASE_DAYS):
            continue
        homepage = package.get("homepage") or package.get("documentation_url")
        domain = company_domain(homepage)
        if not domain:
            continue
        if domain in leads:
            leads[domain].raw_data["packages"].append(name)
            continue
        leads[domain] = RegisterEntry(
            source="pypi_packages",
            external_id=domain,
            company_name=_label(domain),
            country="",
            industry_hint=_topic(dig(package, "metadata", "classifiers")),
            raw_data={
                "packages": [name],
                "homepage": text(homepage),
                "first_release": text(first_release)[:10],
                "keywords": [text(k) for k in package.get("keywords_array") or []][:10],
            },
            domain=domain,
        )
    return ParsedPage(list(leads.values()), len(data))


PYPI_PACKAGES = OpenSource(
    source="pypi_packages",
    host=ECOSYSTEMS_HOST,
    licence="ecosyste.ms data, CC BY-SA 4.0 (attribution)",
    pages=pypi_pages,
    parse=pypi_parse,
    # ecosyste.ms: 5,000 anonymous requests an hour; this stays far below.
    min_interval_seconds=1.0,
)

# ---------------------------------------------------------------- npm registry search
# registry.npmjs.org/-/v1/search, no key. Search has no date sort, so each
# keyword is read 8 pages deep (250 a page) and only packages published in
# the last six months are kept: active software companies, mostly not new.
NPM_HOST = "registry.npmjs.org"
NPM_URL = f"https://{NPM_HOST}/-/v1/search"
NPM_KEYWORDS = ("sdk", "api-client", "ai-agent", "mcp", "saas", "llm")
NPM_PAGE_SIZE = 250
NPM_PAGES_PER_KEYWORD = 8
NPM_LOOKBACK_DAYS = 182


def npm_pages(today: date) -> list[Page]:
    return [
        Page(
            url=f"{NPM_URL}?"
            + urlencode(
                {
                    "text": f"keywords:{keyword}",
                    "size": NPM_PAGE_SIZE,
                    "from": page * NPM_PAGE_SIZE,
                }
            ),
            query=keyword,
            page_size=NPM_PAGE_SIZE,
        )
        for keyword in NPM_KEYWORDS
        for page in range(NPM_PAGES_PER_KEYWORD)
    ]


def npm_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "npm search")
    if not isinstance(data, dict) or not isinstance(data.get("objects"), list):
        raise OpenSourceParseError("unexpected npm search body")
    leads: dict[str, RegisterEntry] = {}
    for result in data["objects"]:
        package = dig(result, "package")
        if not isinstance(package, dict):
            continue
        name = text(package.get("name"))
        if not name or not within(parse_day(package.get("date")), today, NPM_LOOKBACK_DAYS):
            continue
        homepage = dig(package, "links", "homepage")
        domain = company_domain(homepage)
        if not domain:
            continue
        if domain in leads:
            leads[domain].raw_data["packages"].append(name)
            continue
        scope = name[1:].split("/")[0] if name.startswith("@") and "/" in name else None
        leads[domain] = RegisterEntry(
            source="npm_packages",
            external_id=domain,
            company_name=_label(domain),
            country="",
            industry_hint=None,
            raw_data={
                "packages": [name],
                "scope": scope,
                "homepage": text(homepage),
                "published": text(package.get("date"))[:10],
                "keywords": [text(k) for k in package.get("keywords") or []][:10],
            },
            domain=domain,
        )
    return ParsedPage(list(leads.values()), len(data["objects"]))


NPM_PACKAGES = OpenSource(
    source="npm_packages",
    host=NPM_HOST,
    licence="npm public registry metadata (npm terms of use)",
    pages=npm_pages,
    parse=npm_parse,
)
