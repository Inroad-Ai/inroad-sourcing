"""app/domain/fact_resolution.py and identity_key in app/domain/extraction.py:
cardinality semantics (SINGLETON facts collide on fact_type alone so
differing values become detectable conflicts; MULTI_VALUED facts include
the value in their identity so distinct values coexist), dedup/merge,
evidence union on merge, and conflict preservation (both candidates
survive, never silently resolved)."""

from __future__ import annotations

import uuid

from app.domain.extraction import (
    CandidateFact,
    ExtractionWarningCode,
    ExtractorType,
    FactType,
    VerifiedEvidence,
    identity_key,
)
from app.domain.fact_resolution import is_plausible, resolve_facts


def _evidence(excerpt: str, *, source_document_id: uuid.UUID | None = None) -> VerifiedEvidence:
    return VerifiedEvidence(
        source_document_id=source_document_id or uuid.uuid4(),
        excerpt=excerpt,
        chunk_index=0,
        start_offset=None,
        end_offset=None,
    )


def _candidate(fact_type: FactType, value: dict) -> CandidateFact:
    return CandidateFact(
        fact_type=fact_type,
        value=value,
        extractor_type=ExtractorType.COMPANY_PROFILE,
        extractor_version="v1",
        source_document_id=uuid.uuid4(),
        chunk_id="chunk-1",
        evidence=[],
    )


def test_singleton_fact_type_has_fixed_identity_key_regardless_of_value():
    key_a = identity_key(FactType.FOUNDED_YEAR, text="2014")
    key_b = identity_key(FactType.FOUNDED_YEAR, text="2015")
    assert key_a == key_b == "founded_year"


def test_multi_valued_scalar_identity_key_includes_value():
    key_a = identity_key(FactType.TECHNOLOGY, text="Python")
    key_b = identity_key(FactType.TECHNOLOGY, text="Go")
    assert key_a != key_b
    assert key_a == "technology:python"


def test_product_identity_key_uses_name_only():
    key = identity_key(FactType.PRODUCT, name="Stripe Billing")
    assert key == "product:stripe billing"


def test_leader_identity_key_uses_name_only():
    key = identity_key(FactType.LEADER, name="Jane Smith")
    assert key == "leader:jane smith"


def test_identical_values_are_merged_with_unioned_evidence():
    candidate_a = _candidate(FactType.COMPANY_DESCRIPTION, {"text": "We build payments."})
    candidate_b = _candidate(FactType.COMPANY_DESCRIPTION, {"text": "We build payments."})
    key = identity_key(FactType.COMPANY_DESCRIPTION, text="we build payments.")
    triples = [
        (candidate_a, key, [_evidence("quote a")]),
        (candidate_b, key, [_evidence("quote b")]),
    ]
    validated, warnings = resolve_facts(triples, provider="fake", model="fake-model")
    assert len(validated) == 1
    assert len(validated[0].evidence) == 2
    assert warnings == []


def test_duplicate_evidence_from_same_document_is_not_double_counted():
    source_id = uuid.uuid4()
    candidate_a = _candidate(FactType.MISSION, {"text": "Make payments easy."})
    candidate_b = _candidate(FactType.MISSION, {"text": "Make payments easy."})
    key = identity_key(FactType.MISSION, text="make payments easy.")
    triples = [
        (candidate_a, key, [_evidence("same quote", source_document_id=source_id)]),
        (candidate_b, key, [_evidence("same quote", source_document_id=source_id)]),
    ]
    validated, _ = resolve_facts(triples, provider="fake", model="fake-model")
    assert len(validated) == 1
    assert len(validated[0].evidence) == 1


def test_singleton_conflicting_values_both_preserved_with_warning():
    candidate_a = _candidate(FactType.FOUNDED_YEAR, {"text": "2014"})
    candidate_b = _candidate(FactType.FOUNDED_YEAR, {"text": "2015"})
    key = identity_key(FactType.FOUNDED_YEAR, text="2014")  # same key regardless of value
    triples = [
        (candidate_a, key, [_evidence("founded in 2014")]),
        (candidate_b, key, [_evidence("founded in 2015")]),
    ]
    validated, warnings = resolve_facts(triples, provider="fake", model="fake-model")
    assert len(validated) == 2
    values = {v.value["text"] for v in validated}
    assert values == {"2014", "2015"}
    assert len(warnings) == 1
    assert warnings[0].code == ExtractionWarningCode.CONFLICTING_FACT
    assert warnings[0].identity_key == "founded_year"


def test_multi_valued_facts_with_different_values_do_not_conflict():
    candidate_a = _candidate(FactType.TECHNOLOGY, {"text": "Python"})
    candidate_b = _candidate(FactType.TECHNOLOGY, {"text": "Go"})
    triples = [
        (candidate_a, identity_key(FactType.TECHNOLOGY, text="Python"), [_evidence("uses Python")]),
        (candidate_b, identity_key(FactType.TECHNOLOGY, text="Go"), [_evidence("uses Go")]),
    ]
    validated, warnings = resolve_facts(triples, provider="fake", model="fake-model")
    assert len(validated) == 2
    assert warnings == []


def test_product_conflicting_description_preserved_both():
    candidate_a = _candidate(
        FactType.PRODUCT, {"name": "Stripe Billing", "description": "Subscription billing."}
    )
    candidate_b = _candidate(
        FactType.PRODUCT, {"name": "Stripe Billing", "description": "Recurring payments tool."}
    )
    key = identity_key(FactType.PRODUCT, name="Stripe Billing")
    triples = [
        (candidate_a, key, [_evidence("quote 1")]),
        (candidate_b, key, [_evidence("quote 2")]),
    ]
    validated, warnings = resolve_facts(triples, provider="fake", model="fake-model")
    assert len(validated) == 2
    assert len(warnings) == 1
    assert warnings[0].code == ExtractionWarningCode.CONFLICTING_FACT


def test_no_conflict_warning_when_only_one_candidate_in_group():
    candidate = _candidate(FactType.COMPANY_NAME, {"text": "Acme"})
    key = identity_key(FactType.COMPANY_NAME, text="Acme")
    validated, warnings = resolve_facts(
        [(candidate, key, [_evidence("Acme Inc")])], provider="fake", model="fake-model"
    )
    assert len(validated) == 1
    assert warnings == []


def test_different_descriptions_keep_the_best_supported_one_without_a_conflict():
    one = _candidate(FactType.COMPANY_DESCRIPTION, {"text": "A database company"})
    two = _candidate(FactType.COMPANY_DESCRIPTION, {"text": "Fully remote"})
    key = identity_key(FactType.COMPANY_DESCRIPTION, text="x")
    facts, warnings = resolve_facts(
        [(one, key, [_evidence("a")]), (two, key, [_evidence("b"), _evidence("c")])],
        provider="p",
        model="m",
    )
    assert [f.value for f in facts] == [{"text": "Fully remote"}]
    assert warnings == []


def test_a_real_contradiction_is_still_a_conflict():
    one = _candidate(FactType.FOUNDED_YEAR, {"text": "2014"})
    two = _candidate(FactType.FOUNDED_YEAR, {"text": "2016"})
    key = identity_key(FactType.FOUNDED_YEAR, text="x")
    _, warnings = resolve_facts(
        [(one, key, [_evidence("a")]), (two, key, [_evidence("b")])], provider="p", model="m"
    )
    assert [w.code for w in warnings] == [ExtractionWarningCode.CONFLICTING_FACT]


def test_company_size_must_be_a_headcount():
    assert is_plausible(FactType.COMPANY_SIZE, {"text": "2000+ employees"})
    assert is_plausible(FactType.COMPANY_SIZE, {"text": "51-200 people"})
    assert not is_plausible(FactType.COMPANY_SIZE, {"text": "100,000+ GitHub stars"})
    assert not is_plausible(FactType.COMPANY_SIZE, {"text": "a team of developers"})


def test_hiring_status_must_say_something_about_hiring():
    assert is_plausible(FactType.HIRING_STATUS, {"text": "The company is actively hiring."})
    assert not is_plausible(FactType.HIRING_STATUS, {"text": "We'd love to talk to you."})
