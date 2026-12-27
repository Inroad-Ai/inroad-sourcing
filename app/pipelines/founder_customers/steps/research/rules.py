"""Applies the deciding model's verdicts (step 6). The model proposes; these
rules hold: a customer it forgot stays, a kind the founder did not exclude is
never removed for its kind, a customer that is not the kind its customer type
names (or not the size the type states) goes, and a quote counts only when
those exact words were in what was read. Pure."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace

from app.pipelines.founder_customers.core.removed import (
    REMOVED_AGENCY,
    REMOVED_ALREADY_FOUND,
    REMOVED_CHAIN,
    REMOVED_CLOSED,
    REMOVED_COMPETITOR,
    REMOVED_GIANT,
    REMOVED_GOVERNMENT,
    REMOVED_NOT_A_FIT,
    REMOVED_NOT_COMPANY,
    REMOVED_WRONG_PLACE,
)
from app.pipelines.founder_customers.schemas.customer_search import (
    BriefCustomerType,
    ContactRoute,
    FoundCustomer,
    Proof,
)
from app.pipelines.founder_customers.schemas.verdicts import Verdict
from app.pipelines.founder_customers.shared.text import clean_terms, quote_of
from app.pipelines.founder_customers.steps.companies.leads import NOTHING_KNOWN
from app.pipelines.founder_customers.steps.research.page_text import PageText
from app.pipelines.founder_customers.steps.research.people import CompanyStaff, Staff
from app.pipelines.founder_customers.steps.research.prompt import CustomerFacts
from app.pipelines.founder_customers.steps.research.sizes import StaffSize, staff_size
from app.pipelines.founder_customers.steps.research.titles import fit_of, level_of

REASONS = {
    "not_a_fit": REMOVED_NOT_A_FIT,
    "competitor": REMOVED_COMPETITOR,
    "giant": REMOVED_GIANT,
    "chain": REMOVED_CHAIN,
    "agency": REMOVED_AGENCY,
    "government": REMOVED_GOVERNMENT,
    "closed": REMOVED_CLOSED,
    "wrong_place": REMOVED_WRONG_PLACE,
    "not_real": REMOVED_NOT_COMPANY,
    # Already uses the founder's own product: not a new customer to find.
    "already_customer": REMOVED_ALREADY_FOUND,
}
# The model's "type" for a customer that is none of the founder's types.
NO_TYPE = "none"
# Removed only when the founder asked for it (brief.exclude.kinds).
ONLY_IF_EXCLUDED = frozenset({REMOVED_GIANT, REMOVED_CHAIN, REMOVED_AGENCY, REMOVED_GOVERNMENT})
# What a group or a person can be removed for: the rest are about businesses.
GROUP_REASONS = frozenset(
    {REMOVED_NOT_A_FIT, REMOVED_NOT_COMPANY, REMOVED_WRONG_PLACE, REMOVED_CLOSED}
)
MAX_WHY_CHARS = 200
# Shorter is a name or a menu word, which shows nothing.
MIN_QUOTE_CHARS = 12
# Best first: shown by its own words, said but not shown, not checked.
STRONG, POSSIBLE, UNCHECKED = 0, 1, 2
# A sign shorter than this is too common a phrase to call a copy.
MIN_SIGN_WORDS = 3


@dataclass(frozen=True)
class TypeRule:
    """What code holds a customer of one type to: its kind, the size its
    words state, and its signs (which a reason must not repeat as a fact)."""

    kind: str
    size: StaffSize
    signs: tuple[str, ...]


def type_rules(customer_types: Iterable[BriefCustomerType]) -> dict[str, TypeRule]:
    return {
        t.id: TypeRule(t.kind, staff_size(f"{t.name}. {t.description}"), tuple(t.signals))
        for t in customer_types
    }


def ordered_staff(
    staff: Iterable[Staff], buyer_titles: Iterable[str], *, limit: int
) -> tuple[Staff, ...]:
    """The wanted title itself first, then a senior person of the same team,
    then the leader of the company, then the rest by seniority; at most
    `limit`. Rank words alone never make a match."""
    wanted = list(buyer_titles)

    def key(person: Staff) -> tuple[int, int, int, str]:
        fit, position = fit_of(person.title, person.seniority, wanted)
        return (-fit, position, level_of(person.seniority), person.title)

    return tuple(sorted(staff, key=key)[:limit])


def with_people(customer: FoundCustomer, company: CompanyStaff | None) -> FoundCustomer:
    """What the search found of its people: only that someone was found."""
    if company is None or not company.found:
        return customer
    return customer.model_copy(update={"contact": ContactRoute(people_found=True)})


def _buyer(verdict: Verdict, facts: CustomerFacts) -> Staff | None:
    """The person the model chose, only when the number is on that customer's
    own PEOPLE line."""
    return facts.people[verdict.person - 1] if 1 <= verdict.person <= len(facts.people) else None


def _plain(text: str) -> str:
    return " ".join(text.split()).casefold()


def _read_proof(
    quote: str, facts: CustomerFacts, pages: Sequence[PageText], max_chars: int
) -> Proof | None:
    """The quote with the page it is on, when the model was shown those words
    in one line of it."""
    wanted = _plain(quote)
    if len(wanted) < MIN_QUOTE_CHARS or not any(wanted in _plain(x) for x in facts.lines):
        return None
    for page in pages:
        if wanted in _plain(f"{page.title} - {page.description}") or wanted in _plain(page.text):
            return Proof(quote=quote_of(quote, max_chars), url=page.url)
    return None


def _was_found_with(quote: str, customer: FoundCustomer) -> bool:
    wanted = _plain(quote)
    return len(wanted) >= MIN_QUOTE_CHARS and any(wanted in _plain(p.quote) for p in customer.proof)


def _repeats_a_sign(why: str, signs: Iterable[str], facts: CustomerFacts) -> bool:
    """The model's sentence states one of the founder's signs word for word,
    and nothing read about the customer says it: the founder's guess, not a
    fact about them."""
    said = _plain(why)
    read = [_plain(x) for x in (*facts.lines, *(p.quote for p in facts.customer.proof))]
    for sign in map(_plain, signs):
        long_enough = len(sign.split()) >= MIN_SIGN_WORDS
        if long_enough and sign in said and not any(sign in line for line in read):
            return True
    return False


def _kept(
    verdict: Verdict,
    facts: CustomerFacts,
    pages: Sequence[PageText],
    max_chars: int,
    max_proofs: int,
    signs: Sequence[str] = (),
) -> tuple[int, FoundCustomer]:
    customer = facts.customer
    if (buyer := _buyer(verdict, facts)) is not None:
        customer = customer.model_copy(
            update={"contact": customer.contact.model_copy(update={"buyer_id": buyer.person_id})}
        )
    proof = _read_proof(verdict.quote, facts, pages, max_chars)
    shown = proof is not None or _was_found_with(verdict.quote, customer)
    if not shown:
        # Nothing read backs the model's sentence, so it isn't shown either.
        return POSSIBLE, customer
    [why] = clean_terms([verdict.why], limit=1, max_chars=MAX_WHY_CHARS) or [""]
    if why and _repeats_a_sign(why, signs, facts):
        why = ""
    changes: dict[str, object] = {}
    if why:
        known = "" if customer.why == NOTHING_KNOWN else f" {customer.why}"
        changes["why"] = f"{why.rstrip('.')}.{known}"
    if proof is not None:
        changes["proof"] = [proof, *customer.proof][:max_proofs]
    fit = STRONG if verdict.fit.strip().casefold() == "strong" else POSSIBLE
    return fit, customer.model_copy(update=changes)


def _is_giant(verdict: Verdict, giant_staff: int) -> bool:
    return verdict.size.strip().casefold() == "giant" or verdict.staff >= giant_staff


def type_of(verdict: Verdict, customer: FoundCustomer, rules: dict[str, TypeRule]) -> str:
    """The type the customer is judged as: NO_TYPE when the model says it is
    none of the founder's types, another type of the same kind when the model
    names one, else the type it was found for. A missing or unknown answer
    changes nothing."""
    said = verdict.type.strip().casefold()
    if said == NO_TYPE and rules:
        return NO_TYPE
    rule = rules.get(said)
    return said if rule is not None and rule.kind == customer.kind else customer.customer_type


def _off_type(
    verdict: Verdict, customer: FoundCustomer, type_id: str, rules: dict[str, TypeRule]
) -> bool:
    """Not the kind of business its type names, or a known staff count
    outside the size the type states. An unknown count always fits."""
    if type_id == NO_TYPE:
        return True
    rule = rules.get(type_id)
    sized = customer.kind in ("company", "place")
    return rule is not None and sized and not rule.size.allows(verdict.staff)


def _removed_for(
    verdict: Verdict,
    customer: FoundCustomer,
    excluded: set[str],
    giant_staff: int,
    type_id: str,
    rules: dict[str, TypeRule],
) -> str | None:
    """The reason that holds, or None when the customer stays."""
    looks_at_size = customer.kind == "company" and REMOVED_GIANT in excluded
    if looks_at_size and _is_giant(verdict, giant_staff):
        return REMOVED_GIANT
    if not verdict.keep:
        reason = REASONS.get(verdict.reason.strip().casefold(), REMOVED_NOT_A_FIT)
        for_its_kind = customer.kind in ("company", "place") or reason in GROUP_REASONS
        if for_its_kind and (reason not in ONLY_IF_EXCLUDED or reason in excluded):
            return reason
    return REMOVED_NOT_A_FIT if _off_type(verdict, customer, type_id, rules) else None


def decide(
    sent: Sequence[CustomerFacts],
    verdicts: Iterable[Verdict],
    *,
    pages: dict[int, list[PageText]],
    excluded_kinds: Iterable[str],
    max_quote_chars: int,
    max_proofs: int,
    giant_staff: int,
    customer_types: Iterable[BriefCustomerType] = (),
) -> tuple[list[FoundCustomer], Counter[str], int]:
    """(kept, removed by reason, how many the model gave no verdict for).
    Kept customers are ranked again: strong ones first, and within the same
    fit the earlier rank stands. Without `customer_types` no type is checked."""
    by_number: dict[int, Verdict] = {}
    for given in verdicts:
        by_number.setdefault(given.number, given)
    excluded = set(excluded_kinds)
    rules = type_rules(customer_types)
    removed: Counter[str] = Counter()
    kept: list[tuple[int, int, FoundCustomer]] = []
    missing = 0
    for facts in sent:
        verdict = by_number.get(facts.number)
        if verdict is None:
            missing += 1
            kept.append((UNCHECKED, facts.customer.rank, facts.customer))
            continue
        type_id = type_of(verdict, facts.customer, rules)
        reason = _removed_for(verdict, facts.customer, excluded, giant_staff, type_id, rules)
        if reason is not None:
            removed[reason] += 1
            continue
        if type_id != facts.customer.customer_type:
            moved = facts.customer.model_copy(update={"customer_type": type_id})
            facts = replace(facts, customer=moved)
        rule = rules.get(type_id)
        fit, customer = _kept(
            verdict,
            facts,
            pages.get(facts.number, []),
            max_quote_chars,
            max_proofs,
            rule.signs if rule else (),
        )
        kept.append((fit, customer.rank, customer))
    kept.sort(key=lambda entry: entry[:2])
    return (
        [c.model_copy(update={"rank": i + 1}) for i, (_, _, c) in enumerate(kept)],
        removed,
        missing,
    )
