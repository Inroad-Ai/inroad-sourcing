"""Synthetic first-party pages for the PR #8 extraction and provider tests.
Every person, address and company here is invented."""

from __future__ import annotations

import json

DOMAIN = "acme.test"


def page(body: str, *, head: str = "", title: str = "Team") -> str:
    return f"<html><head><title>{title}</title>{head}</head><body>{body}</body></html>"


def card(name: str, title: str = "", *, extra: str = "", cls: str = "member") -> str:
    role = f'<p class="role">{title}</p>' if title else ""
    return f'<div class="{cls}"><h3>{name}</h3>{role}{extra}</div>'


def grid(*cards: str, heading: str = "Our Team", cls: str = "grid") -> str:
    return f'<section><h2>{heading}</h2><div class="{cls}">{"".join(cards)}</div></section>'


def mailto(address: str) -> str:
    return f'<a href="mailto:{address}">Email</a>'


def link(url: str, text: str = "LinkedIn") -> str:
    return f'<a href="{url}">{text}</a>'


def json_ld(*nodes: dict) -> str:
    return f'<script type="application/ld+json">{json.dumps(list(nodes))}</script>'


TEAM_PAGE = page(
    grid(
        card(
            "Jane Doe",
            "Chief Executive Officer",
            extra=mailto(f"jane@{DOMAIN}") + link("https://www.linkedin.com/in/jane-doe-acme"),
        ),
        card("Ola Nordmann", "VP Engineering", extra=mailto(f"ola@{DOMAIN}")),
        card("Ana María López", "Head of People"),
    )
    + grid(
        card("Kofi Mensah", "Chair"),
        card("Mei Chen", "Independent Director"),
        heading="Board of Directors",
    )
    + grid(
        card("Ravi Patel", "Advisor"),
        card("Sara Berg", "Strategy Advisor"),
        heading="Advisory Board",
    )
)
