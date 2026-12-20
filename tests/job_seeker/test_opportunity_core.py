"""The opportunity index's pure rules: evidence, projectors, query, ranking."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from app.pipelines.job_seeker.core import ranking
from app.pipelines.job_seeker.core.evidence import EvidenceIn, EvidenceType, Tier, tokens
from app.pipelines.job_seeker.core.projectors import (
    header_countries,
    header_workplace,
    posting_evidence,
    signal_evidence,
)
from app.pipelines.job_seeker.core.query import PlaceRule, build_query

NOW = datetime(2026, 12, 1, tzinfo=UTC)


def _ev(kind=EvidenceType.OPEN_ROLE, domain="a.com", title="Backend Engineer", **kw):
    return EvidenceIn(
        domain=domain,
        evidence_type=kind,
        source="s",
        external_ref=kw.pop("ref", "1"),
        title=title,
        url=None,
        observed_at=kw.pop("observed_at", NOW),
        role_tokens=kw.pop("role_tokens", tokens(title)),
        **kw,
    )


def _query(**kw):
    base = dict(
        roles=["Backend Engineer"], keywords=[], locations=[], remote=False, onsite=False,
        relocation=False, relocation_places=[], include_early=False, limit=10,
    )  # fmt: skip
    base.update(kw)
    return build_query(**base)


def test_tokens_keep_distinct_words_over_two_chars():
    assert tokens("Sr. Backend Engineer, backend (C++)") == ("backend", "engineer", "c++")


def test_freshness_runs_from_the_right_date():
    opening = _ev(observed_at=NOW)
    assert opening.fresh_until == NOW + timedelta(days=7)
    post = _ev(EvidenceType.HIRING_POST, event_at=NOW - timedelta(days=10))
    assert post.fresh_until == NOW + timedelta(days=35)
    assert post.tier is Tier.LIKELY_HIRING


def test_posting_needs_a_domain_and_a_title():
    row = {
        "id": "p1", "provider": "ashby", "domain": "Acme.com", "title": " Backend  Engineer ",
        "source_url": "https://x", "last_seen_at": NOW, "locations": ["Dubai, UAE"],
        "country": "AE", "workplace_type": "remote", "posted_at": None,
    }  # fmt: skip
    item = posting_evidence(row)
    assert item and item.domain == "acme.com" and item.source == "ats:ashby"
    assert item.title == "Backend Engineer" and item.countries == ("AE",)
    assert posting_evidence({**row, "domain": ""}) is None
    assert posting_evidence({**row, "title": ""}) is None


def _signal(kind, **kw):
    return {
        "id": "s1", "provider": "hn", "domain": "acme.com", "signal_type": kind,
        "lifecycle_status": "active", "title": "Acme is hiring a backend engineer",
        "description": "remote ok", "normalized_url": "https://n", "event_date": date(2026, 11, 20),
        "first_observed_at": NOW, "last_observed_at": NOW, **kw,
    }  # fmt: skip


def test_hiring_post_matches_roles_but_funding_never_does():
    hiring = signal_evidence(_signal("hiring_announcement"))
    funding = signal_evidence(_signal("funding"))
    assert hiring and hiring.evidence_type is EvidenceType.HIRING_POST
    assert {"backend", "engineer"} <= set(hiring.role_tokens)
    assert funding and funding.role_tokens == ()


def test_inactive_or_other_signals_are_not_evidence():
    assert signal_evidence(_signal("hiring_announcement", lifecycle_status="invalidated")) is None
    assert signal_evidence(_signal("product_launch")) is None


def test_place_rules():
    assert _query(onsite=True, locations=["Dubai", "United Arab Emirates"]).place_rule is (
        PlaceRule.HOME_ONLY
    )
    assert _query(remote=True).place_rule is PlaceRule.REMOTE_ONLY
    assert _query(remote=True, onsite=True).place_rule is PlaceRule.ANY
    assert (
        _query(onsite=True, relocation=True, locations=["Dubai, UAE"]).place_rule is PlaceRule.ANY
    )
    assert _query(onsite=True).place_rule is PlaceRule.ANY  # no home country: no filter


def test_home_country_is_read_from_the_last_location():
    assert _query(locations=["Lahore", "Pakistan"]).home_country == "PK"


def test_open_role_outranks_post_outranks_funding():
    groups = {
        "f.com": [_ev(EvidenceType.FUNDING, "f.com", "Raised", role_tokens=())],
        "h.com": [_ev(EvidenceType.HIRING_POST, "h.com")],
        "o.com": [_ev(domain="o.com")],
    }
    out = ranking.rank(groups, keywords=(), home_country=None, now=NOW)
    assert [r.domain for r in out] == ["o.com", "h.com", "f.com"]


def test_several_kinds_and_home_country_add_points():
    one = [_ev(domain="a.com", countries=("PK",))]
    two = [*one, _ev(EvidenceType.FUNDING, "a.com", ref="2", role_tokens=())]
    base = ranking.score(one, keywords=(), home_country=None, now=NOW)
    assert ranking.score(two, keywords=(), home_country=None, now=NOW) > base
    assert ranking.score(one, keywords=(), home_country="PK", now=NOW) == base + 10


@pytest.mark.parametrize(
    ("title", "countries", "workplace"),
    [
        ("Helmsted | Founding AI Engineer | REMOTE (US) | Full-time", ("US",), "remote"),
        ("Planlab.ai | | Engineer (Design) | ONSITE in London, UK | Visa", ("GB",), "onsite"),
        ("Enthought | Tokyo, Japan | Senior Infra Engineer | HYBRID", ("JP",), "hybrid"),
        (
            "Namespace | San Francisco, CA / Zurich, Switzerland / Germany | REMOTE or HYBRID",
            ("US", "CH", "DE"),
            None,
        ),
        (
            "Quantum Rise | Chicago IL or Remote (US, Brazil or EU) | Full-time",
            ("US", "BR"),
            "remote",
        ),
        # A bare short code is a role or a state as often as a country.
        ("Acme | ML Engineer | CA | Remote", (), "remote"),
        # The company segment is never read, and no pipes means no header.
        ("Germany Labs | Engineer | Remote", (), "remote"),
        ("Tinfoil (YC P25) is hiring an engineer in San Francisco", (), None),
        ("Covenant | Leads | US | Full-time | https://uk.example.com", ("US",), None),
    ],
)
def test_hiring_headers_give_places_and_work_arrangement(title, countries, workplace):
    assert header_countries(title) == countries
    assert header_workplace(title) == workplace


def test_a_hiring_post_takes_its_headers_places():
    item = signal_evidence(
        _signal("hiring_announcement", title="Acme | Backend Engineer | ONSITE in Berlin, Germany")
    )
    assert item and item.countries == ("DE",) and item.workplace_type == "onsite"
