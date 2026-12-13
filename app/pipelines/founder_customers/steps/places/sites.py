"""Is a place's listed website its own? Many list a social profile, a
delivery app or a directory page instead. Pure."""

from __future__ import annotations

from app.pipelines.founder_customers.shared.text import domain_of

# Matched on the name before the ending, so yelp.com and yelp.co.uk are one
# entry. Found by counting the sites that differently named places share in
# London, Lahore, San Francisco and Toronto (2026-12-12).
_SHARED_SITES = frozenset(
    {
        # social and short links
        "bit",
        "facebook",
        "fb",
        "instagram",
        "linkedin",
        "linktr",
        "pinterest",
        "reddit",
        "threads",
        "tiktok",
        "tinyurl",
        "twitter",
        "wa",
        "whatsapp",
        "x",
        "youtu",
        "youtube",
        # Google pages
        "forms",
        "g",
        "goo",
        "google",
        "share",
        # ordering, booking and menus
        "alleatapp",
        "chefonline",
        "deliveroo",
        "doordash",
        "foodpanda",
        "groupon",
        "grubhub",
        "hungryhouse",
        "just-eat",
        "menupages",
        "opentable",
        "order",
        "pizzaorder",
        "postmates",
        "resy",
        "sevenrooms",
        "take-a-way",
        "takeaway-finder",
        "toasttab",
        "ubereats",
        # directories
        "1map",
        "allinlondon",
        "bigreddirectory",
        "companieslist",
        "companiesintheuk",
        "localstore",
        "london-se1",
        "londononline",
        "londontown",
        "scoresonthedoors",
        "stepschools",
        "tipped",
        "tripadvisor",
        "vezro",
        "view",
        "yell",
        "yelp",
        "yp",
    }
)


def own_site(website: str | None) -> str | None:
    """The place's own domain, or None when the link is someone else's page."""
    domain = domain_of(website)
    if domain is None or domain.split(".", 1)[0] in _SHARED_SITES:
        return None
    return domain
