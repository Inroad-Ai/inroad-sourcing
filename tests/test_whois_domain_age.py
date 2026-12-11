"""WHOIS domain age (WhoisFreaks): parser, credit-capped service, DB helpers.
No real network."""

from __future__ import annotations

import json
from datetime import date

import httpx
import pytest

from app.db import register_discoveries as register_db
from app.discovery import whoisfreaks
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.jobs import worker
from app.jobs.register_common import API_POLICY
from app.net.fetcher import SafeFetcher
from app.services import whois_domain_age
from tests.mock_transport import StreamingMockTransport, streaming_response

_WHOIS = {
    "status": True,
    "domain_name": "circuithub.com",
    "create_date": "2008-04-17",
    "expiry_date": "2029-04-17",
    "domain_registrar": {"registrar_name": "GoDaddy.com, LLC"},
    "registrant_contact": {"name": "Jane Doe", "email_address": "jane@example.com"},
}


async def _no_sleep(_: float) -> None:
    return None


def test_parse_keeps_dates_and_registrar_never_contacts():
    age = whoisfreaks.parse_whois(json.dumps(_WHOIS).encode(), "circuithub.com")
    assert (age.created_on, age.expires_on, age.registrar) == (
        date(2008, 4, 17),
        date(2029, 4, 17),
        "GoDaddy.com, LLC",
    )
    assert "jane" not in repr(age).lower()


def test_parse_rejects_garbage_and_reads_remaining_credits():
    with pytest.raises(whoisfreaks.WhoisParseError):
        whoisfreaks.parse_whois(b"<html/>", "x.com")
    body = json.dumps({"apiCredits": {"totalCredits": 500, "servedRequest": 3}}).encode()
    assert whoisfreaks.parse_remaining_credits(body) == 497


def _handler(remaining: int, seen: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path.endswith("/usage"):
            body = {"apiCredits": {"totalCredits": remaining, "servedRequest": 0}}
        else:
            body = {**_WHOIS, "domain_name": request.url.params["domainName"]}
        return streaming_response(200, content=json.dumps(body).encode())

    return handler


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining,cap,expected", [(500, 2, 2), (22, 10, 2), (20, 10, 0)])
async def test_service_never_spends_past_the_cap_or_the_reserve(remaining, cap, expected):
    seen: list[str] = []
    saved: list[whoisfreaks.DomainAge] = []

    async def save(age):
        saved.append(age)

    fetcher = SafeFetcher(API_POLICY, transport=StreamingMockTransport(_handler(remaining, seen)))
    outcome = await whois_domain_age.run(
        fetcher=fetcher,
        policy=API_POLICY,
        api_key="k",
        save=save,
        cap=cap,
        domains=["a.com", "b.com", "c.com"],
        sleep=_no_sleep,
    )
    await fetcher.aclose()
    assert outcome.saved == len(saved) == expected
    assert seen[0].endswith("/usage") and len(seen) == 1 + expected


def test_the_cron_is_registered_with_a_fixed_job_id():
    assert "whois-domain-age" in {c.job_id for c in worker.WorkerSettings.cron_jobs}


@pytest.mark.asyncio
async def test_db_helpers_pick_leads_with_a_domain_and_merge_the_age(db_session):
    entries = [
        RegisterEntry(
            source=RegisterSource.YC,
            external_id="a",
            company_name="A",
            country="US",
            raw_data={"batch": "W12"},
            domain="a.com",
        ),
        RegisterEntry(source=RegisterSource.YC, external_id="b", company_name="B", country="US"),
    ]
    await register_db.insert_batch(db_session, entries)
    leads = await register_db.leads_missing_domain_age(db_session, 10)
    assert [d for _, d in leads] == ["a.com"]
    await register_db.set_domain_age(db_session, leads[0][0], {"domain_created_on": "2008-04-17"})
    assert await register_db.leads_missing_domain_age(db_session, 10) == []
