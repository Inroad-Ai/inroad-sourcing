from __future__ import annotations

import pytest

from app.utils.domain import is_valid_domain, normalize_domain


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("stripe.com", "stripe.com"),
        ("https://stripe.com", "stripe.com"),
        ("https://stripe.com/", "stripe.com"),
        ("https://www.stripe.com", "stripe.com"),
        ("http://www.stripe.com/pricing", "stripe.com"),
        ("WWW.STRIPE.COM", "stripe.com"),
        ("  stripe.com  ", "stripe.com"),
        ("https://stripe.com/pricing?x=1", "stripe.com"),
        ("https://stripe.com/pricing#plans", "stripe.com"),
        ("https://stripe.com/pricing?x=1#plans", "stripe.com"),
        ("stripe.com.", "stripe.com"),
        ("sub.stripe.com", "sub.stripe.com"),
    ],
)
def test_normalize_domain(raw: str, expected: str) -> None:
    assert normalize_domain(raw) == expected


@pytest.mark.parametrize(
    "domain",
    ["stripe.com", "sub.stripe.com", "acme.co.uk", "a.io"],
)
def test_is_valid_domain_accepts_well_formed_domains(domain: str) -> None:
    assert is_valid_domain(domain) is True


@pytest.mark.parametrize(
    "domain",
    [
        "",
        "not a domain",
        "stripe",
        "stripe.",
        ".com",
        "-stripe.com",
        "stripe-.com",
        "a" * 254,
    ],
)
def test_is_valid_domain_rejects_invalid_domains(domain: str) -> None:
    assert is_valid_domain(domain) is False
