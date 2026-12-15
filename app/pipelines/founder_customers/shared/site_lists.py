"""Websites that are never a company of their own: social, forums, job
boards, review sites and blog hosts."""

from __future__ import annotations

from app.discovery.company_candidates import THIRD_PARTY_DOMAINS

# Lists and reviews of products, blogs and Q&A: they write about products
# but are not one.
_NOT_A_PRODUCT_SITE = frozenset(
    {
        "g2.com",
        "capterra.com",
        "getapp.com",
        "softwareadvice.com",
        "trustradius.com",
        "trustpilot.com",
        "producthunt.com",
        "alternativeto.net",
        "saasworthy.com",
        "stackshare.io",
        "stackoverflow.com",
        "stackexchange.com",
        "dev.to",
        "hashnode.com",
        "hashnode.dev",
        "wordpress.com",
        "blogspot.com",
        "pinterest.com",
        "slideshare.net",
        "scribd.com",
        "yelp.com",
        "tripadvisor.com",
        "amazon.com",
        "ebay.com",
        "apple.com",
        "microsoft.com",
        "nytimes.com",
        "theverge.com",
        "wired.com",
        "businessinsider.com",
    }
)
NOT_COMPETITOR_DOMAINS = THIRD_PARTY_DOMAINS | _NOT_A_PRODUCT_SITE
