"""The GDELT provider (app/services/gdelt_signals.py, app/signals/gdelt.py):
query and response parsing, identity rules, metadata-only provenance, every
failure mode, and that every request passes the gate and the budget. No
real GDELT request is ever made: a scripted transport stands in for it."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.core.rate_gate import RateGateDenied, RateGateUnavailable
from app.domain.budget import SignalBudget
from app.domain.signal_outcomes import ProviderOutcome
from app.domain.signal_policy import DEFAULT_SIGNAL_POLICY, GDELT_LIMITS
from app.domain.signals import (
    ClaimSource,
    EvidenceCheck,
    EvidenceKind,
    IndependentVerification,
    ParticipantBasis,
    PublisherRelation,
    SignalFailureCode,
    SignalProvider,
    SignalType,
    SourceKind,
)
from app.services import gdelt_signals
from app.services.gdelt_signals import GdeltRequest, GdeltSignalProvider
from app.signals.gdelt import (
    DOC_API,
    GdeltParseError,
    artlist_url,
    build_query,
    parse_artlist,
    parse_seen,
    query_names,
)
from tests.mock_transport import StreamingMockTransport, streaming_response

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
SEEN = "20261015T090000Z"
REQUEST = GdeltRequest(domain="acme.com", company_site="acme.com", company_names=("Acme Robotics",))
JSON = {"content-type": "application/json; charset=utf-8"}


class Clock:
    def __call__(self) -> float:
        return 0.0


class FakeGate:
    def __init__(self, error: Exception | None = None) -> None:
        self.acquired = 0
        self.cooldowns = 0
        self.error = error

    async def acquire(self, *, remaining_seconds: float) -> None:
        if self.error:
            raise self.error
        self.acquired += 1

    async def cooldown(self) -> None:
        self.cooldowns += 1


class Api:
    """Scripted GDELT: successive responses, every request recorded. A
    callable is a factory, for an answer repeated indefinitely (a streamed
    response can only be read once)."""

    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.hits: list[str] = []

    def transport(self) -> StreamingMockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.hits.append(str(request.url))
            answer = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
            return answer() if callable(answer) else answer

        return StreamingMockTransport(handle)


def ok(*articles: dict, raw: bytes | None = None) -> httpx.Response:
    body = raw if raw is not None else json.dumps({"articles": list(articles)}).encode()
    return streaming_response(200, content=body, headers=JSON)


def article(title: str, url: str = "https://news.example.org/a", **extra) -> dict:
    return {
        "url": url,
        "title": title,
        "seendate": SEEN,
        "domain": "news.example.org",
        "language": "English",
        **extra,
    }


async def collect(
    api: Api, request: GdeltRequest = REQUEST, *, gate=None, policy=DEFAULT_SIGNAL_POLICY
):
    gate = gate or FakeGate()
    budget = SignalBudget(policy, clock=Clock())
    provider = GdeltSignalProvider(
        gate=gate, policy=policy, transport=api.transport(), clock=lambda: NOW
    )
    batch = await provider.collect(request, budget)
    return batch, budget, gate


def candidates(batch):
    return [c for item in batch.items for c in item.candidates]


# --- query and parsing -------------------------------------------------------------------------


def test_queries_quote_only_safe_distinctive_names():
    assert build_query(["Acme Robotics"]) == '"Acme Robotics" sourcelang:english'
    assert (
        build_query(["Acme Robotics", "Acme"]) == '("Acme Robotics" OR "Acme") sourcelang:english'
    )
    assert query_names(['Acme" OR "x', "AI", "a" * 70, "Acme Robotics", "acme robotics"]) == [
        "Acme Robotics"
    ]
    assert build_query([]) is None


def test_the_request_uses_only_documented_parameters():
    url = artlist_url('"Acme Robotics" sourcelang:english', max_records=75)
    assert url.startswith(DOC_API + "?")
    assert parse_qs(urlsplit(url).query) == {
        "query": ['"Acme Robotics" sourcelang:english'],
        "mode": ["artlist"],
        "format": ["json"],
        "maxrecords": ["75"],
        "sort": ["datedesc"],
    }
    with pytest.raises(ValueError):
        artlist_url("x", max_records=251)


def test_parsing_keeps_well_formed_records_and_counts_the_rest():
    body = json.dumps(
        {"articles": [article("Acme raises $40M"), {"title": "no url"}, "junk", article("")]}
    ).encode()
    parsed = parse_artlist(body, max_records=75)
    assert [r.title for r in parsed.records] == ["Acme raises $40M"]
    assert parsed.malformed == 3
    assert parsed.records[0].seen_at == datetime(2026, 10, 15, 9, tzinfo=UTC)


def test_no_results_is_an_empty_list():
    assert parse_artlist(b"{}", max_records=75).records == []


@pytest.mark.parametrize(
    "body",
    [b"", b"   ", b"Your search contained a phrase that was too short.", b"[]", b'{"articles": 5}'],
)
def test_errors_never_read_as_no_news(body):
    with pytest.raises(GdeltParseError):
        parse_artlist(body, max_records=75)


@pytest.mark.parametrize("raw", ["2026-10-15", "20261015", None, 5, "20261345T000000Z"])
def test_unparseable_seen_dates_are_dropped(raw):
    assert parse_seen(raw) is None


# --- identity --------------------------------------------------------------------


@pytest.mark.parametrize(
    "names",
    [(), ("Linear",), ("AI",), ("News",), ('Acme" OR "Globex',), ("x" * 80,)],
)
async def test_without_a_distinctive_name_nothing_is_queried(names):
    api = Api(ok())
    batch, budget, gate = await collect(api, replace(REQUEST, company_names=names))
    assert (batch.outcome, batch.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.AMBIGUOUS_IDENTITY,
    )
    assert (api.hits, budget.requests_made, gate.acquired) == ([], 0, 0)


async def test_a_named_subject_headline_is_a_metadata_only_unverified_claim():
    api = Api(ok(article("Acme Robotics raises $40M Series B")))
    batch, budget, gate = await collect(api)
    assert batch.outcome is ProviderOutcome.SUCCEEDED
    (candidate,) = candidates(batch)
    assert candidate.signal_type is SignalType.FUNDING
    assert candidate.identity.publisher_relation is PublisherRelation.THIRD_PARTY
    assert candidate.identity.participant_basis is ParticipantBasis.NAMED_SUBJECT
    assert candidate.claim_source is ClaimSource.THIRD_PARTY_REPORT
    assert candidate.evidence_check is EvidenceCheck.PROVIDER_METADATA_ONLY
    assert candidate.independent_verification is IndependentVerification.UNVERIFIED
    assert [e.kind for e in candidate.evidence] == [EvidenceKind.PROVIDER_TITLE]
    source = candidate.source
    assert source.kind is SourceKind.NEWS_INDEX_RECORD
    assert source.provider_seen_at == datetime(2026, 10, 15, 9, tzinfo=UTC)
    assert source.published_at is None  # seendate is never a publication date
    assert candidate.event_date is None  # nor an event date
    # index metadata can never show a claim is absent from the article
    assert batch.items[0].classification_complete is False
    # the article URL is data; only the GDELT API was contacted
    assert api.hits and all(hit.startswith(DOC_API) for hit in api.hits)
    assert budget.requests_made == len(api.hits) == batch.stats.requests_made == gate.acquired


@pytest.mark.parametrize(
    "title",
    [
        "Globex raises $10M Series A",  # another subject
        "Why Acme Robotics matters",  # a mention
        "Acme Robotics Bank raises $5M",  # a different company sharing a prefix
        "We raised our Series B",  # first person is never a third party's claim
        "acme robotics raises $40M",  # not written as the proper noun
        "Globex acquires Acme Robotics",  # (valid - see below) control for the others
    ][:-1],
)
async def test_mentions_and_other_subjects_produce_nothing_and_are_not_kept(title):
    api = Api(ok(article(title)))
    batch, _, _ = await collect(api)
    assert batch.items == ()
    assert batch.outcome is ProviderOutcome.SUCCEEDED


async def test_the_company_as_the_acquired_party_is_still_named():
    api = Api(ok(article("Globex acquires Acme Robotics")))
    batch, _, _ = await collect(api)
    (candidate,) = candidates(batch)
    assert candidate.claim_role is not None and candidate.claim_role.value == "acquired"


async def test_records_from_the_companys_own_site_belong_to_first_party():
    api = Api(ok(article("Acme Robotics raises $40M", url="https://www.acme.com/news/b")))
    batch, _, _ = await collect(api)
    assert batch.items == () and batch.stats.items_out_of_scope == 1


async def test_non_english_old_and_duplicate_records_are_skipped():
    old = (NOW - timedelta(days=200)).strftime("%Y%m%dT%H%M%SZ")
    api = Api(
        ok(
            article("Acme Robotics raises $40M", url="https://a.example/1"),
            article("Acme Robotics raises $40M", url="https://a.example/1?utm_source=x"),
            article("Acme Robotics lève 40 M$", url="https://b.example/1", language="French"),
            article("Acme Robotics raises $9M", url="https://c.example/1", seendate=old),
        )
    )
    batch, _, _ = await collect(api)
    assert [item.source.normalized_url for item in batch.items] == ["https://a.example/1"]
    assert (batch.stats.items_unclassified, batch.stats.items_out_of_window) == (1, 1)


async def test_an_explicit_date_in_the_headline_is_the_only_event_date():
    api = Api(ok(article("Acme Robotics raises $40M Series B in March 2026")))
    batch, _, _ = await collect(api)
    (candidate,) = candidates(batch)
    assert candidate.event_date is not None and candidate.event_date.start.month == 3


# --- failures --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (
            streaming_response(200, content=b"not json", headers=JSON),
            SignalFailureCode.MALFORMED_CONTENT,
        ),
        (streaming_response(200, content=b"", headers=JSON), SignalFailureCode.MALFORMED_CONTENT),
        (
            streaming_response(
                200, content=b"phrase too short", headers={"content-type": "text/html"}
            ),
            SignalFailureCode.UNSUPPORTED_CONTENT,
        ),
        (streaming_response(404), SignalFailureCode.NOT_FOUND),
        (streaming_response(403), SignalFailureCode.UNEXPECTED_STATUS),
    ],
)
async def test_bad_answers_fail_safely(response, code):
    batch, _, _ = await collect(Api(response))
    assert (batch.outcome, batch.failure_code, batch.items) == (ProviderOutcome.FAILED, code, ())


async def test_partly_malformed_listings_are_partial():
    api = Api(ok(article("Acme Robotics raises $40M"), {"url": 5}))
    batch, _, _ = await collect(api)
    assert (batch.outcome, batch.failure_code) == (
        ProviderOutcome.PARTIAL,
        SignalFailureCode.MALFORMED_CONTENT,
    )
    assert len(batch.items) == 1


async def test_an_oversized_response_is_refused():
    big = b'{"articles": [' + b'{"title": "x"},' * 80_000 + b"{}]}"
    batch, _, _ = await collect(Api(ok(raw=big)))
    assert batch.failure_code is SignalFailureCode.RESPONSE_TOO_LARGE


async def test_a_429_sets_the_shared_cooldown_and_stops():
    api = Api(streaming_response(429), ok(article("Acme Robotics raises $40M")))
    batch, budget, gate = await collect(api)
    assert (batch.outcome, batch.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.RATE_LIMITED,
    )
    assert (gate.cooldowns, len(api.hits), budget.requests_made) == (1, 1, 1)


async def test_a_5xx_is_retried_once_through_the_gate():
    api = Api(streaming_response(503), ok(article("Acme Robotics raises $40M")))
    batch, budget, gate = await collect(api)
    assert batch.outcome is ProviderOutcome.SUCCEEDED
    assert (len(api.hits), gate.acquired, budget.requests_made) == (2, 2, 2)


async def test_repeated_5xx_stops_at_the_request_limit():
    api = Api(lambda: streaming_response(503))
    batch, budget, gate = await collect(api)
    assert (batch.outcome, batch.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.PROVIDER_UNAVAILABLE,
    )
    assert len(api.hits) == budget.requests_made == gate.acquired == GDELT_LIMITS.max_requests


async def test_a_redirect_is_refused_without_following_it():
    api = Api(streaming_response(302, headers={"location": f"{DOC_API}?moved=1"}))
    batch, budget, _ = await collect(api)
    assert batch.failure_code is SignalFailureCode.REDIRECT_REJECTED
    assert len(api.hits) == budget.requests_made == 1  # the hop was never made


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (RateGateUnavailable("redis down"), SignalFailureCode.RATE_GATE_UNAVAILABLE),
        (RateGateDenied(wait_ms=0, retry_after_ms=1000), SignalFailureCode.RATE_LIMITED),
    ],
)
async def test_a_closed_gate_means_no_request(error, code):
    api = Api(ok(article("Acme Robotics raises $40M")))
    batch, budget, _ = await collect(api, gate=FakeGate(error))
    assert (batch.outcome, batch.failure_code) == (ProviderOutcome.FAILED, code)
    assert (api.hits, budget.requests_made) == ([], 0)


async def test_budget_exhaustion_is_reported_not_raised():
    tight = replace(
        DEFAULT_SIGNAL_POLICY,
        providers={
            **DEFAULT_SIGNAL_POLICY.providers,
            SignalProvider.GDELT: replace(GDELT_LIMITS, max_requests=1, max_requests_per_host=1),
        },
    )
    api = Api(streaming_response(503))
    batch, budget, _ = await collect(api, policy=tight)
    assert batch.failure_code is SignalFailureCode.PROVIDER_UNAVAILABLE
    assert budget.requests_made == 1


async def test_a_bug_costs_the_provider_not_the_run(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("parser bug")

    monkeypatch.setattr(gdelt_signals, "parse_artlist", boom)
    batch, _, _ = await collect(Api(ok()))
    assert (batch.outcome, batch.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.UNEXPECTED_ERROR,
    )


def test_the_gdelt_fetch_policy_cannot_hide_requests_from_the_gate():
    fetch = GDELT_LIMITS.fetch
    assert fetch is not None and fetch.max_retries == 0 and fetch.max_redirects == 0
    with pytest.raises(ValueError):
        replace(GDELT_LIMITS, fetch=replace(fetch, max_retries=1))
    with pytest.raises(ValueError):
        replace(GDELT_LIMITS, fetch=None)


async def test_a_record_tagged_non_english_is_never_classified():
    """GDELT can carry an English-looking headline on a record in another
    language (e.g. a translated title): the language tag, not the text,
    decides - the rules are only validated for English sources."""
    api = Api(ok(article("Acme Robotics raises $40M Series B", language="Spanish")))
    batch, _, _ = await collect(api)
    assert batch.items == ()
    assert batch.stats.items_unclassified == 1


async def test_first_person_rules_never_run_on_third_party_headlines():
    """Not merely rejected later by the contract: the classifier must not
    produce a first-person claim from a third party at all."""
    api = Api(ok(article("We raised our $40M Series B")))
    batch, _, _ = await collect(api)
    assert batch.items == ()
    assert batch.stats.items_invalid == 0
