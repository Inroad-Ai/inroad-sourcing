"""Pure rules for matching a mention to a company's own site (DESIGN.md
section 19): which of an item's links may be the company's site, and
whether the name that site gives itself is the mentioned name. Nothing
here fetches.

The name check is the safety boundary, not the link filter: a link to a
platform, a customer or a news site leads to a homepage that names someone
else, and that is a rejection. The filter only saves requests on hosts that
can never be one company's own site."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from app.discovery.scope_policy import registrable_domain
from app.domain.signal_identity import MentionLink
from app.signals.aliases import clean_name
from app.utils.domain import research_target

# Registrable domains that host many companies' pages (profiles, repos,
# forms, job boards, link shorteners). Their homepage is never one
# company's own.
PLATFORM_DOMAINS = frozenset(
    {
        "airtable.com",
        "angel.co",
        "applicantstack.com",
        "applytojob.com",
        "ashbyhq.com",
        "bamboohr.com",
        "bit.ly",
        "breezy.hr",
        "calendly.com",
        "forms.gle",
        "github.com",
        "github.io",
        "google.com",
        "greenhouse.io",
        "grnh.se",
        "icims.com",
        "jobvite.com",
        "lever.co",
        "linkedin.com",
        "lnkd.in",
        "medium.com",
        "myworkdayjobs.com",
        "notion.site",
        "oraclecloud.com",
        "recruitee.com",
        "smartrecruiters.com",
        "substack.com",
        "teamtailor.com",
        "twitter.com",
        "typeform.com",
        "wellfound.com",
        "workable.com",
        "workatastartup.com",
        "x.com",
        "ycombinator.com",
        "youtu.be",
        "youtube.com",
    }
)
_DOMAIN_LIKE = re.compile(r"^[^\s.]+\.[a-z]{2,}$")
_NOT_ALNUM = re.compile(r"[^0-9a-z]+")
# Title separators need spaces around them ("Acme | Home", "Acme - Robots"),
# except a colon, which follows the name directly ("Acme: robots").
_TITLE_SEPARATOR = re.compile(r"\s+[|–—·-]\s+|\s*\|\s*|:\s+")
_MIN_KEY_CHARS = 2
# A name shortened to its first words ("Odin" for "ODIN Labs") is only
# accepted when that much is distinctive and the domain carries it.
_MIN_PREFIX_KEY_CHARS = 4


@dataclass(frozen=True)
class SiteCandidate:
    domain: str  # registrable: the domain a resolution would name
    link: MentionLink  # the item's link that points at it

    @property
    def label(self) -> str:
        return self.domain.split(".", 1)[0]


def site_candidates(links: Sequence[MentionLink], *, limit: int) -> tuple[SiteCandidate, ...]:
    """Distinct registrable domains the item links to, in the item's order,
    that could be one company's own site."""
    candidates: dict[str, SiteCandidate] = {}
    for link in links:
        if link.board_provider is not None:
            continue
        domain = research_target(registrable_domain(link.host))
        if domain is None or domain in PLATFORM_DOMAINS or domain in candidates:
            continue
        candidates[domain] = SiteCandidate(domain=domain, link=link)
        if len(candidates) == limit:
            break
    return tuple(candidates.values())


def matching_site_name(name: str, site_names: Iterable[str], *, label: str) -> str | None:
    """The first of the site's own names that is `name` - ignoring case,
    spacing, punctuation, legal suffixes and a domain-like name's TLD - or,
    failing that, one that shares its leading words with `name` when the
    shared part is distinctive and the domain's label contains it ("Odin"
    on useodin.com is "ODIN Labs, Inc.")."""
    names = list(site_names)
    wanted = name_keys(name)
    exact = next((site for site in names if wanted and name_keys(site) & wanted), None)
    if exact is not None:
        return exact
    return next((site for site in names if _shares_leading_words(name, site, label)), None)


def matching_title(name: str, title: str) -> str | None:
    """The segment of a homepage title ("Acme | Robots for farms") that is
    exactly `name`, under the same equivalence as a site name. Never a
    prefix: a title is not the site naming itself."""
    wanted = name_keys(name)
    if not wanted:
        return None
    segments = (segment.strip() for segment in _TITLE_SEPARATOR.split(title))
    return next((s for s in segments if s and name_keys(s) & wanted), None)


def name_keys(name: str) -> frozenset[str]:
    cleaned = clean_name(name).casefold()
    forms = {cleaned}
    if _DOMAIN_LIKE.match(cleaned):
        forms.add(cleaned.rsplit(".", 1)[0])
    keys = {_NOT_ALNUM.sub("", form) for form in forms}
    return frozenset(key for key in keys if len(key) >= _MIN_KEY_CHARS)


def _words(name: str) -> list[str]:
    return [word for word in _NOT_ALNUM.split(clean_name(name).casefold()) if word]


def _shares_leading_words(name: str, site_name: str, label: str) -> bool:
    shorter, longer = sorted((_words(name), _words(site_name)), key=len)
    if not shorter or len(shorter) == len(longer) or longer[: len(shorter)] != shorter:
        return False
    return len("".join(shorter)) >= _MIN_PREFIX_KEY_CHARS and shorter[0] in label
