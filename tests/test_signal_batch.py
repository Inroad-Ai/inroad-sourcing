"""SignalBatch / ObservedItem / GoneObservation invariants
(app/domain/signal_batch.py) - what persistence may assume about its input."""

from __future__ import annotations

import pytest

from app.domain.signal_batch import GoneObservation, InvalidBatchError, ObservedItem
from app.domain.signal_outcomes import ProviderOutcome
from app.domain.signals import SignalFailureCode, SignalProvider
from tests.signal_db_helpers import ago, batch, claim, gone, item, observed

D = "acme.test"


def test_a_valid_batch_and_its_usability():
    page = item(D)
    assert batch(D, observed(page, claim(page, D))).usable is True
    failed = batch(D, outcome=ProviderOutcome.FAILED, failure_code=SignalFailureCode.TIMEOUT)
    assert failed.usable is False


@pytest.mark.parametrize("outcome", [ProviderOutcome.DISABLED, ProviderOutcome.SKIPPED])
def test_providers_that_did_not_run_have_no_batch(outcome):
    with pytest.raises(InvalidBatchError):
        batch(D, outcome=outcome)


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        (ProviderOutcome.FAILED, None),
        (ProviderOutcome.PARTIAL, None),
        (ProviderOutcome.SUCCEEDED, SignalFailureCode.TIMEOUT),
    ],
)
def test_failure_code_goes_with_failed_and_partial_only(outcome, code):
    with pytest.raises(InvalidBatchError):
        batch(D, outcome=outcome, failure_code=code)


@pytest.mark.parametrize("outcome", [ProviderOutcome.FAILED, ProviderOutcome.NO_SOURCES])
def test_failed_and_no_sources_batches_carry_no_observations(outcome):
    code = SignalFailureCode.TIMEOUT if outcome is ProviderOutcome.FAILED else None
    with pytest.raises(InvalidBatchError):
        batch(D, observed(item(D)), outcome=outcome, failure_code=code)


def test_a_candidate_must_belong_to_its_item():
    with pytest.raises(InvalidBatchError):
        ObservedItem(source=item(D, "news/a"), candidates=(claim(item(D, "news/b"), D),))


def test_duplicate_claims_in_one_item_are_rejected():
    page = item(D)
    with pytest.raises(InvalidBatchError):
        observed(page, claim(page, D), claim(page, D))


def test_one_observation_per_source_item():
    page = item(D)
    with pytest.raises(InvalidBatchError):
        batch(D, observed(page), observed(item(D, revision="r2")))


def test_a_source_cannot_be_both_present_and_gone():
    with pytest.raises(InvalidBatchError):
        batch(D, observed(item(D)), gone_=(gone(D, at=ago(1)),))


def test_candidates_must_be_for_the_batch_domain_and_classifier():
    page = item(D)
    with pytest.raises(InvalidBatchError):
        batch("other.test", observed(page, claim(page, D)))
    with pytest.raises(InvalidBatchError):
        batch(D, observed(page, claim(page, D)), classifier_version="v-next")


@pytest.mark.parametrize("status", [200, 301, 429, 500, 503])
def test_only_404_and_410_are_gone(status):
    with pytest.raises(InvalidBatchError):
        GoneObservation(SignalProvider.FIRST_PARTY, f"https://{D}/x", status, ago(1))


def test_items_from_another_provider_are_rejected():
    with pytest.raises(InvalidBatchError):
        batch(D, gone_=(GoneObservation(SignalProvider.GDELT, f"https://{D}/x", 404, ago(1)),))
