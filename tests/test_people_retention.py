"""Retention and erasure specification (DESIGN.md 8.3-8.5). Values are
provisional (D5); these tests pin the rules Stage 2's SQL must match."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.domain.people import PeopleInvariantError
from app.domain.people_retention import (
    DEFAULT_RETENTION_POLICY,
    DELETION_ORDER,
    ERASURE_SCOPE_STATEMENT,
    PERSONAL_ROW_CLASSES,
    RetentionPolicy,
    RowClass,
    absence_expired,
    observation_expired,
    operational_expired,
    page_purgeable,
    page_revision_purgeable,
    person_purgeable,
    suppression_expired,
)
from tests.people_helpers import NOW

DAY = timedelta(days=1)
TICK = timedelta(microseconds=1)


def test_provisional_defaults():
    policy = DEFAULT_RETENTION_POLICY
    assert policy.observation_retention == 90 * DAY
    assert policy.absence_retention == 90 * DAY
    assert policy.page_revision_retention == 90 * DAY
    assert policy.operational_retention == 365 * DAY
    assert policy.review_output_retention == 30 * DAY


@pytest.mark.parametrize("check", [observation_expired, absence_expired])
def test_ninety_day_boundary(check):
    assert not check(NOW - 90 * DAY, NOW)
    assert check(NOW - 90 * DAY - TICK, NOW)


def test_operational_boundary():
    assert not operational_expired(NOW - 365 * DAY, NOW)
    assert operational_expired(NOW - 365 * DAY - TICK, NOW)


def test_person_goes_only_when_nothing_is_left():
    assert person_purgeable(remaining_affiliations=0, remaining_channels=0)
    assert not person_purgeable(remaining_affiliations=1, remaining_channels=0)
    assert not person_purgeable(remaining_affiliations=0, remaining_channels=1)


def test_referenced_revision_is_never_purged():
    old = NOW - 400 * DAY
    assert not page_revision_purgeable(referenced=True, last_observed_at=old, now=NOW)
    assert page_revision_purgeable(referenced=False, last_observed_at=old, now=NOW)
    assert not page_revision_purgeable(referenced=False, last_observed_at=NOW - DAY, now=NOW)
    assert page_purgeable(remaining_revisions=0)
    assert not page_purgeable(remaining_revisions=1)


def test_suppression_is_never_purged_by_retention():
    assert suppression_expired() is False
    assert RowClass.SUPPRESSION not in PERSONAL_ROW_CLASSES


def test_deletion_order_is_child_first_and_complete():
    assert set(DELETION_ORDER) == PERSONAL_ROW_CLASSES
    position = {row: index for index, row in enumerate(DELETION_ORDER)}
    # child -> parent pairs that foreign keys will enforce in Stage 2
    for child, parent in [
        (RowClass.EVIDENCE, RowClass.ROLE),
        (RowClass.EVIDENCE, RowClass.CHANNEL),
        (RowClass.EVIDENCE, RowClass.AFFILIATION),
        (RowClass.EVIDENCE, RowClass.PAGE_REVISION),
        (RowClass.ROLE, RowClass.AFFILIATION),
        (RowClass.AFFILIATION, RowClass.PERSON),
        (RowClass.CHANNEL, RowClass.PERSON),
        (RowClass.ABSENCE, RowClass.PERSON),
        (RowClass.ABSENCE, RowClass.PAGE_REVISION),
        (RowClass.PAGE_REVISION, RowClass.PAGE),
    ]:
        assert position[child] < position[parent], (child, parent)


def test_erasure_statement_makes_no_hard_deletion_claim():
    text = ERASURE_SCOPE_STATEMENT.lower()
    assert "backups" in text and "persist" in text
    for overclaim in ("permanently", "irreversibl", "everywhere", "completely removed"):
        assert overclaim not in text


def test_policy_validation_and_naive_times():
    with pytest.raises(ValueError):
        RetentionPolicy(observation_retention=timedelta(0))
    with pytest.raises(PeopleInvariantError):
        observation_expired(NOW.replace(tzinfo=None), NOW)
