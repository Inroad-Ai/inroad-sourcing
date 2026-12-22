"""GDELT signal provider - experimental, disabled. Nothing
calls it yet; it will be wired behind a flag that defaults to off, and the
enablement gates in inroad-docs docs/architecture/services/sourcing.md apply.

GDELT is a third-party news *index*. What it returns is metadata about
articles - a headline, a URL, a publisher domain and the time GDELT saw it -
and that is all this provider ever has:

- No record URL is ever fetched. Every signal is `third_party_report` +
  `provider_metadata_only` + `unverified`, and is never current by default
  (app/domain/signal_freshness.py).
- `seendate` is `provider_seen_at`: never a publication date, never an
  event date. The only event date possible is one stated in the headline.
- Identity: the query uses only company names that came from the company's
  own site metadata (never the bare domain label), each distinctive enough
  to be usable (app/signals/aliases.py) and safe to quote. None -> failed /
  ambiguous_identity, with no request made. A record becomes a claim only
  if a name is the grammatical subject of the headline's event phrase
  (named-subject rules; first-person rules never apply to third parties).
  Mentions, other subjects, records on the company's own site and
  non-English records produce nothing - and records that produce no claim
  are not kept at all.

Every request passes the shared rate gate first (app/core/rate_gate.py),
with no hidden retries or redirect hops (the GDELT fetch policy forbids
both, and the policy validation refuses a gated provider that allows them).
A retry - after a 502/503/504 or a network error - goes back through the
gate and the request budget. A 429 sets the shared cooldown and stops.
Like the first-party provider, it returns a SignalBatch and never raises
for a collection failure."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from app.core.logging import exception_fields
from app.core.rate_gate import RateGate, RateGateError
from app.discovery.url_normalizer import normalize
from app.domain.budget import SignalBudget, SignalBudgetExceededError
from app.domain.signal_batch import ObservedItem, SignalBatch
from app.domain.signal_outcomes import ProviderOutcome, ProviderStats
from app.domain.signal_policy import DEFAULT_SIGNAL_POLICY, SignalCollectionPolicy
from app.domain.signals import (
    MAX_TITLE_CHARS,
    EvidenceExcerpt,
    EvidenceKind,
    IdentityAssessment,
    InvalidSignalError,
    PublisherRelation,
    SignalCandidate,
    SignalFailureCode,
    SignalProvider,
    SourceItem,
    SourceKind,
    failure_code_for_fetch,
    failure_code_for_status,
    site_key,
)
from app.net.fetcher import FetchedResponse, FetchError, SafeFetcher
from app.signals.aliases import CompanyAliases
from app.signals.classifier import TextBlock, classify
from app.signals.dates import plausible
from app.signals.gdelt import (
    GDELT_HOST,
    GdeltParseError,
    GdeltRecord,
    artlist_url,
    build_query,
    parse_artlist,
    query_names,
)
from app.signals.text import truncate
from app.utils.domain import is_valid_domain

logger = logging.getLogger(__name__)

GDELT = SignalProvider.GDELT
_ALLOWED_HOSTS = frozenset({GDELT_HOST})
_JSON = ("application/json",)
_RETRYABLE_STATUS = frozenset({502, 503, 504})
_RETRYABLE_FAILURES = frozenset({SignalFailureCode.NETWORK_ERROR, SignalFailureCode.TIMEOUT})


@dataclass(frozen=True)
class GdeltRequest:
    """`company_site` is the site_key the first-party provider resolved for
    the domain; `company_names` are names from that site's own metadata
    (og:site_name, Organization JSON-LD) - never guessed."""

    domain: str
    company_site: str
    company_names: tuple[str, ...]


class GdeltSignalProvider:
    def __init__(
        self,
        *,
        gate: RateGate,
        policy: SignalCollectionPolicy = DEFAULT_SIGNAL_POLICY,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._gate = gate
        self._policy = policy
        self._limits = policy.limits_for(GDELT)
        self._transport = transport
        self._clock = clock

    async def collect(self, request: GdeltRequest, budget: SignalBudget) -> SignalBatch:
        started_at = self._clock()
        stats = ProviderStats()

        def batch(
            outcome: ProviderOutcome,
            code: SignalFailureCode | None,
            items: tuple[ObservedItem, ...] = (),
        ) -> SignalBatch:
            stats.requests_made = budget.requests_for_provider(GDELT)
            return SignalBatch(
                domain=request.domain,
                provider=GDELT,
                outcome=outcome,
                started_at=started_at,
                failure_code=code,
                stats=stats,
                items=items,
            )

        try:
            aliases = CompanyAliases.from_names(request.company_names)
            names = query_names(list(aliases.usable))
            query = build_query(names)
            if query is None or not is_valid_domain(request.domain) or not request.company_site:
                return batch(ProviderOutcome.FAILED, SignalFailureCode.AMBIGUOUS_IDENTITY)
            url = artlist_url(query, max_records=self._limits.max_items_per_source)

            response, code = await self._fetch(url, budget)
            if response is None:
                return batch(ProviderOutcome.FAILED, code)
            stats.sources_found = stats.sources_read = 1
            try:
                parsed = parse_artlist(response.body, max_records=self._limits.max_items_per_source)
            except GdeltParseError:
                return batch(ProviderOutcome.FAILED, SignalFailureCode.MALFORMED_CONTENT)

            items = self._observe(parsed.records, request, aliases, stats)
            if parsed.malformed:
                stats.items_invalid += parsed.malformed
                return batch(ProviderOutcome.PARTIAL, SignalFailureCode.MALFORMED_CONTENT, items)
            return batch(ProviderOutcome.SUCCEEDED, None, items)
        except Exception as exc:
            logger.error(
                "signals.gdelt.unexpected_error", extra={"extra_fields": exception_fields(exc)}
            )
            return batch(ProviderOutcome.FAILED, SignalFailureCode.UNEXPECTED_ERROR)

    async def _fetch(
        self, url: str, budget: SignalBudget
    ) -> tuple[FetchedResponse | None, SignalFailureCode | None]:
        """At most `max_requests` attempts, each one gated and budgeted."""
        scope = budget.scope(GDELT, GDELT_HOST)
        fetcher = SafeFetcher(self._limits.fetch or self._policy.fetch, transport=self._transport)
        failure = SignalFailureCode.PROVIDER_UNAVAILABLE
        try:
            for attempt in range(self._limits.max_requests):
                last = attempt + 1 == self._limits.max_requests
                try:
                    await self._gate.acquire(remaining_seconds=scope.remaining_time())
                except RateGateError as exc:
                    return None, exc.code
                try:
                    response = await asyncio.wait_for(
                        fetcher.fetch(
                            url,
                            budget=scope,
                            accept_content_types=_JSON,
                            allowed_hosts=_ALLOWED_HOSTS,
                        ),
                        timeout=scope.remaining_time(),
                    )
                except SignalBudgetExceededError as exc:
                    return None, exc.code
                except TimeoutError:
                    return None, SignalFailureCode.DEADLINE_EXCEEDED
                except FetchError as exc:
                    failure = failure_code_for_fetch(exc.reason)
                    if failure in _RETRYABLE_FAILURES and not last:
                        continue
                    return None, failure

                if response.status_code == 429:
                    # Best effort: even if the cooldown cannot be recorded, stop.
                    with contextlib.suppress(RateGateError):
                        await self._gate.cooldown()
                    return None, SignalFailureCode.RATE_LIMITED
                if response.status_code in _RETRYABLE_STATUS and not last:
                    failure = SignalFailureCode.PROVIDER_UNAVAILABLE
                    continue
                if not response.is_success:
                    return None, failure_code_for_status(response.status_code)
                return response, None
            return None, failure
        finally:
            await fetcher.aclose()

    def _observe(
        self,
        records: list[GdeltRecord],
        request: GdeltRequest,
        aliases: CompanyAliases,
        stats: ProviderStats,
    ) -> tuple[ObservedItem, ...]:
        now = self._clock()
        seen_urls: set[str] = set()
        items: list[ObservedItem] = []
        for record in records:
            if len(items) >= self._limits.max_items:
                stats.limits_hit.append(SignalFailureCode.ITEM_LIMIT_REACHED)
                break
            stats.items_seen += 1
            url = normalize(record.url)
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                stats.items_invalid += 1
                continue
            if site_key(parts.hostname) == request.company_site:
                stats.items_out_of_scope += 1  # the company's own site: first-party's job
                continue
            if url in seen_urls:
                continue  # one observation per source item
            seen_urls.add(url)
            if record.language and record.language.strip().lower() != "english":
                stats.items_unclassified += 1  # the rules are English-only
                continue
            seen_at = plausible(record.seen_at, observed_at=now)
            if seen_at and seen_at < now - self._limits.lookback:
                stats.items_out_of_window += 1
                continue
            item = self._item(record, url, parts.hostname, seen_at, now, request, aliases, stats)
            if item is not None:
                items.append(item)
        return tuple(items)

    def _item(
        self,
        record: GdeltRecord,
        url: str,
        host: str,
        seen_at: datetime | None,
        now: datetime,
        request: GdeltRequest,
        aliases: CompanyAliases,
        stats: ProviderStats,
    ) -> ObservedItem | None:
        title = truncate(record.title, MAX_TITLE_CHARS)[0]
        try:
            source = SourceItem(
                provider=GDELT,
                kind=SourceKind.NEWS_INDEX_RECORD,
                url=record.url[:2048],
                normalized_url=url,
                publisher_host=host,
                title=title,
                observed_at=now,
                revision_hash=_record_hash(record),
                provider_seen_at=seen_at,
            )
        except InvalidSignalError:
            stats.items_invalid += 1
            return None
        result = classify(
            [TextBlock(EvidenceKind.PROVIDER_TITLE, title)],
            aliases=aliases,
            first_party=False,
            published_at=None,  # GDELT gives no publication date
        )
        candidates: list[SignalCandidate] = []
        for claim in result.claims:
            try:
                candidates.append(
                    SignalCandidate(
                        domain=request.domain,
                        signal_type=claim.signal_type,
                        identity=IdentityAssessment(
                            domain=request.domain,
                            publisher_relation=PublisherRelation.THIRD_PARTY,
                            participant_basis=claim.basis,
                            matched_alias=claim.matched_alias,
                            company_site=request.company_site,
                        ),
                        source=source,
                        title=title,
                        evidence=tuple(
                            EvidenceExcerpt(text, kind, rule, source.revision_hash)
                            for kind, text, rule in claim.excerpts
                        ),
                        claim_role=claim.role,
                        claim_subject=claim.claim_subject,
                        counterparty=claim.counterparty,
                        event_date=claim.event_date,
                    )
                )
            except InvalidSignalError:
                stats.items_invalid += 1
        if not candidates:
            # Third-party headlines that are not claims about this company
            # are not kept (retention): only counted.
            if result.participant_not_established:
                stats.items_identity_not_established += 1
            else:
                stats.items_unclassified += 1
            return None
        unique = {candidate.identity_key: candidate for candidate in candidates}
        stats.candidates += len(unique)
        # An index record is metadata, never the article: it cannot show that
        # a claim is absent from the source.
        return ObservedItem(
            source=source, candidates=tuple(unique.values()), classification_complete=False
        )


def _record_hash(record: GdeltRecord) -> str:
    """The revision of an index record: the provider's own fields."""
    fields = [
        record.url,
        record.title,
        record.seen_at.isoformat() if record.seen_at else None,
        record.domain,
        record.language,
    ]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()
