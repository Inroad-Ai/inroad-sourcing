"""Deterministic fact dedup/conflict resolution. Pure - no I/O, no LLM
call to decide which of two conflicting facts is "true" (see module
docstring in app/domain/extraction.py - conflict resolution is explicitly
out of scope for this PR; both candidates are preserved)."""

from __future__ import annotations

import re

from app.domain.extraction import (
    CandidateFact,
    FactType,
    ExtractionWarning,
    ExtractionWarningCode,
    ValidatedFact,
    VerifiedEvidence,
)


# Different pages word these differently without disagreeing, so they are not
# conflicts: one value is kept (the one with the most evidence, the earliest on
# a tie). Workplace policy covers several aspects and keeps every value.
_ONE_BEST = frozenset(
    {
        FactType.COMPANY_DESCRIPTION,
        FactType.MISSION,
        FactType.BUSINESS_MODEL,
        FactType.HIRING_STATUS,
    }
)
_NEVER_CONFLICT = _ONE_BEST | {FactType.WORKPLACE_POLICY}

_HEADCOUNT = re.compile(
    r"\d[\d,.]*\s*(?:k|\+|-\s*\d[\d,.]*)?\s*(?:full[- ]time\s+)?"
    r"(?:employees|people|team members|teammates|staff|colleagues|professionals|workers)\b",
    re.IGNORECASE,
)
_HIRING = re.compile(
    r"\b(hiring|open (?:roles|positions|jobs)|openings|we.re growing|join (?:us|our)|"
    r"(?:looking|searching) for|recruiting|vacanc|careers?)\b",
    re.IGNORECASE,
)


def is_plausible(fact_type: FactType, value: dict) -> bool:
    """Whether a claim is the right kind of thing for its type: a headcount
    for company size ("100,000+ GitHub stars" is not one), a hiring statement
    for hiring status ("We'd love to talk to you" is not one)."""
    text = value.get("text")
    if not isinstance(text, str):
        return True
    if fact_type is FactType.COMPANY_SIZE:
        return bool(_HEADCOUNT.search(text))
    if fact_type is FactType.HIRING_STATUS:
        return bool(_HIRING.search(text))
    return True


def _values_equal(a: dict, b: dict) -> bool:
    return a == b


def resolve_facts(
    candidates: list[tuple[CandidateFact, str, list[VerifiedEvidence]]],
    *,
    provider: str,
    model: str,
) -> tuple[list[ValidatedFact], list[ExtractionWarning]]:
    """Groups already-evidence-verified candidates by
    (fact_type, identity_key). Within a group: identical values merge into
    one ValidatedFact with evidence unioned (deduped by
    (source_document_id, excerpt)); differing values are NOT merged - each
    survives as its own ValidatedFact, and a CONFLICTING_FACT warning is
    recorded once per group that has more than one distinct value. Callers
    pass (candidate, identity_key, verified_evidence) triples - identity_key
    and verified evidence are computed by the caller (app/services/
    extraction.py), since both need policy/chunk context this module
    doesn't have."""
    groups: dict[tuple[str, str], list[tuple[CandidateFact, list[VerifiedEvidence]]]] = {}
    for candidate, key, evidence in candidates:
        groups.setdefault((candidate.fact_type.value, key), []).append((candidate, evidence))

    validated: list[ValidatedFact] = []
    warnings: list[ExtractionWarning] = []

    for (fact_type_value, key), items in groups.items():
        fact_type = items[0][0].fact_type
        merged_by_value: dict[str, tuple[dict, list[VerifiedEvidence]]] = {}
        for candidate, evidence in items:
            value_sig = repr(sorted(candidate.value.items()))
            if value_sig in merged_by_value:
                existing_value, existing_evidence = merged_by_value[value_sig]
                merged_evidence = _merge_evidence(existing_evidence, evidence)
                merged_by_value[value_sig] = (existing_value, merged_evidence)
            else:
                merged_by_value[value_sig] = (candidate.value, list(evidence))

        distinct_values = list(merged_by_value.values())
        if fact_type in _ONE_BEST and len(distinct_values) > 1:
            distinct_values = [max(distinct_values, key=lambda item: len(item[1]))]
        if len(distinct_values) > 1 and fact_type not in _NEVER_CONFLICT:
            warnings.append(
                ExtractionWarning(
                    code=ExtractionWarningCode.CONFLICTING_FACT,
                    message=(
                        f"{len(distinct_values)} conflicting values for "
                        f"fact_type={fact_type_value} identity_key={key}"
                    ),
                    fact_type=fact_type,
                    identity_key=key,
                )
            )

        for value, evidence in distinct_values:
            representative = items[0][0]
            validated.append(
                ValidatedFact(
                    fact_type=fact_type,
                    value=value,
                    identity_key=key,
                    extractor_type=representative.extractor_type,
                    extractor_version=representative.extractor_version,
                    provider=provider,
                    model=model,
                    evidence=evidence,
                )
            )

    return validated, warnings


def _merge_evidence(
    existing: list[VerifiedEvidence], new: list[VerifiedEvidence]
) -> list[VerifiedEvidence]:
    seen = {(e.source_document_id, e.excerpt) for e in existing}
    merged = list(existing)
    for e in new:
        key = (e.source_document_id, e.excerpt)
        if key not in seen:
            seen.add(key)
            merged.append(e)
    return merged
