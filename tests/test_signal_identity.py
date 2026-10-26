"""Mention and identity-resolution contracts (app/domain/signal_identity.py).
Pure - no network, no database."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.domain.signal_identity import (
    MAX_MENTION_LINKS,
    MAX_MENTION_NAME_CHARS,
    MAX_PROOF_STEPS,
    Mention,
    MentionLink,
    ProofKind,
    ProofStep,
    Resolution,
    ResolutionMethod,
    ResolutionStatus,
)
from app.domain.signals import InvalidSignalError, SignalInvariant

DECIDED = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
PROOF = (
    ProofStep(ProofKind.ITEM_LINK, "https://acme.test/"),
    ProofStep(ProofKind.SITE_URL, "https://acme.test/"),
    ProofStep(ProofKind.SITE_NAME, "Acme"),
)


def _raises(code: SignalInvariant):
    return pytest.raises(InvalidSignalError, match=f"^{code.value}:")


def resolution(**overrides) -> Resolution:
    values = {
        "status": ResolutionStatus.RESOLVED,
        "method": ResolutionMethod.ITEM_LINK_SITE_NAME,
        "decided_at": DECIDED,
        "resolver_version": "v1",
        "domain": "acme.test",
        "proof": PROOF,
    }
    values.update(overrides)
    return Resolution(**values)


def test_the_mention_key_ignores_spacing_and_case_only():
    assert Mention("Acme  Robotics").mention_key == Mention(" acme robotics ").mention_key
    assert Mention("Acme Robotics").mention_key != Mention("Acme Robots").mention_key
    assert len(Mention("Acme").mention_key) == 32


@pytest.mark.parametrize(
    ("build", "code"),
    [
        (lambda: Mention(""), SignalInvariant.EMPTY_TEXT),
        (lambda: Mention("x" * (MAX_MENTION_NAME_CHARS + 1)), SignalInvariant.TEXT_TOO_LONG),
        (
            lambda: Mention(
                "Acme",
                links=tuple(
                    MentionLink(f"https://s{n}.test/", f"s{n}.test")
                    for n in range(MAX_MENTION_LINKS + 1)
                ),
            ),
            SignalInvariant.TEXT_TOO_LONG,
        ),
        (lambda: MentionLink("", "acme.test"), SignalInvariant.EMPTY_TEXT),
        (
            lambda: MentionLink("https://jobs.lever.co/acme", "jobs.lever.co", "lever", None),
            SignalInvariant.INCOMPLETE_BOARD_REFERENCE,
        ),
        (lambda: ProofStep(ProofKind.SITE_NAME, " "), SignalInvariant.EMPTY_TEXT),
    ],
)
def test_malformed_mentions_and_proof_are_refused(build, code):
    with _raises(code):
        build()


def test_a_resolution_needs_its_domain_and_proof():
    assert resolution().domain == "acme.test"
    with _raises(SignalInvariant.RESOLUTION_NEEDS_PROOF):
        resolution(domain=None)
    with _raises(SignalInvariant.RESOLUTION_NEEDS_PROOF):
        resolution(proof=())


@pytest.mark.parametrize("status", [ResolutionStatus.AMBIGUOUS, ResolutionStatus.REJECTED])
def test_an_unresolved_decision_may_have_no_candidate_or_proof(status):
    decision = resolution(status=status, domain=None, proof=())
    assert decision.domain is None and decision.proof == ()


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"decided_at": datetime(2026, 10, 26, 12, 0)}, SignalInvariant.NAIVE_DATETIME),
        ({"resolver_version": ""}, SignalInvariant.EMPTY_TEXT),
        ({"resolver_version": "v" * 21}, SignalInvariant.TEXT_TOO_LONG),
        ({"domain": ""}, SignalInvariant.EMPTY_TEXT),
        ({"proof": PROOF * MAX_PROOF_STEPS}, SignalInvariant.TEXT_TOO_LONG),
    ],
)
def test_malformed_resolutions_are_refused(overrides, code):
    with _raises(code):
        resolution(**overrides)
