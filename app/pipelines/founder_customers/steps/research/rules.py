"""Applies the deciding model's verdicts (step 6). The model proposes; these
rules hold: a customer it forgot stays, a kind the founder did not exclude is
never removed for its kind, a customer that is not the kind its customer type
names (or not the size the type states) goes, and a quote counts only when
those exact words were in what was read. Pure."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date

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
    BriefProduct,
    BriefRule,
    ContactRoute,
    FoundCustomer,
    Proof,
    RuleAnswer,
)
from app.pipelines.founder_customers.schemas.verdicts import Verdict
from app.pipelines.founder_customers.shared.text import clean_terms, domain_of, quote_of
from app.pipelines.founder_customers.steps.companies.leads import GITHUB, NOTHING_KNOWN
from app.pipelines.founder_customers.steps.research.page_text import PageText
from app.pipelines.founder_customers.steps.research.people import CompanyStaff, Staff
from app.pipelines.founder_customers.steps.research.prompt import CustomerFacts
from app.pipelines.founder_customers.steps.research.rule_answers import answers_of, with_answers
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
GITHUB_SITE = "github.com"
# Best first: shown by its own words, said but not shown, not checked.
STRONG, POSSIBLE, UNCHECKED = 0, 1, 2
# A why with this share of its three-word runs taken from the founder's own
# product text copies the pitch. Sharing topic words alone is not copying: a
# scraping product's customer may well scrape websites itself.
COPY_RUN = 3
MAX_COPIED_SHARE = 0.5
# A reason built from the customer's own site is cut here, at a word.
MAX_SITE_SAYS_CHARS = 160
# A proof needs this many words besides the company's own name to say anything.
MIN_PROOF_WORDS = 2
_ALNUM = re.compile(r"[^\W_]+", re.UNICODE)
# "... to help <customer> ...", "would help them ...": what the product would
# do for the customer, not something the customer does.
_HELPS = r"\bhelp(?:s|ing)?\s+(?:{customer}|them)\b"
# The search's own list of matched words, such as: Mentions "a", "b".
_MENTIONS = re.compile(r'Mentions (?:"[^"]*"(?:, )?)+\.\s*')
_NAME_WORDS = frozenset(
    {"inc", "ltd", "llc", "plc", "gmbh", "corp", "co", "company", "logo", "the", "com", "www"}
)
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


def _runs(text: str) -> set[tuple[str, ...]]:
    words = _ALNUM.findall(text.casefold())
    return {tuple(words[i : i + COPY_RUN]) for i in range(len(words) - COPY_RUN + 1)}


def copies_product(why: str, product: BriefProduct | None) -> bool:
    """The why describes the product or its maker instead of this customer:
    it names the product, or copies the product's own pitch closely."""
    if product is None:
        return False
    if _names(product.name.strip(), why):
        return True
    runs = _runs(why)
    if not runs:
        return False
    own = set().union(*(_runs(t) for t in (product.one_liner, product.description)))
    return len(runs & own) / len(runs) >= MAX_COPIED_SHARE


def _names(name: str, text: str) -> bool:
    return bool(name) and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.I) is not None


def about_the_customer(why: str, customer: str, product: BriefProduct | None) -> str | None:
    """The why, or None when it is about the founder's product instead: it
    names the product, or says what the product would help the customer do.
    Never rewritten into a fact about the customer, since nothing read says
    the customer does it; what the search found stands in for it."""
    name = product.name.strip() if product is not None else ""
    if _names(name, why):
        return None
    if re.search(_HELPS.format(customer=re.escape(customer)), why, re.I):
        return None
    return why


def _given_twice(verdicts: Iterable[Verdict]) -> set[str]:
    """Whys the model wrote for more than one customer: about none of them."""
    counts = Counter(_plain(v.why) for v in verdicts if v.keep and v.why.strip())
    return {why for why, count in counts.items() if count > 1}


def says_something(quote: str, customer: FoundCustomer) -> bool:
    """More than the company's own name, its website or a word next to them."""
    domain = domain_of(customer.url) or ""
    own = set(_ALNUM.findall(f"{customer.name} {domain}".casefold())) | _NAME_WORDS
    left = [w for w in _ALNUM.findall(quote.casefold()) if w not in own and len(w) >= 2]
    return len(left) >= MIN_PROOF_WORDS


def with_real_proof(customer: FoundCustomer) -> FoundCustomer:
    """Without the proofs that carry nothing but its name, such as a logo on a
    competitor's customer page."""
    proof = [p for p in customer.proof if says_something(p.quote, customer)]
    if len(proof) == len(customer.proof):
        return customer
    return customer.model_copy(update={"proof": proof})


def _known_why(customer: FoundCustomer) -> str:
    """What the search itself found about the customer, or nothing."""
    return "" if customer.why == NOTHING_KNOWN else customer.why


def _cut(text: str, max_chars: int) -> str:
    text = " ".join(text.split())
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rsplit(" ", 1)[0].rstrip(",;:") + "..."


def _site_says(customer: FoundCustomer, pages: Sequence[PageText], proof: Proof | None) -> str:
    """What the customer's own site says it is, else the line read there that
    shows the need. Its own words, never a model's; empty when neither says
    more than its name."""
    for text in [*(p.description for p in pages), proof.quote if proof else ""]:
        if text and says_something(text, customer):
            return f'Their site says: "{_cut(text, MAX_SITE_SAYS_CHARS)}"'
    return ""


def _found_why(
    known: str, customer: FoundCustomer, pages: Sequence[PageText], proof: Proof | None
) -> str:
    """The search's reason, with a bare list of matched words, or nothing at
    all, replaced by what the customer's own site says when it was read."""
    said = _site_says(customer, pages, proof)
    if not said:
        return known
    if not known or known == NOTHING_KNOWN:
        return said
    return _MENTIONS.sub(f"{said} ", known, count=1).strip()


def _was_found_with(quote: str, customer: FoundCustomer) -> bool:
    wanted = _plain(quote)
    return len(wanted) >= MIN_QUOTE_CHARS and any(wanted in _plain(p.quote) for p in customer.proof)


def _found_proof(quote: str, customer: FoundCustomer, max_chars: int) -> Proof | None:
    """The quote with the page the search itself read it on."""
    wanted = _plain(quote)
    if len(wanted) < MIN_QUOTE_CHARS:
        return None
    for proof in customer.proof:
        if wanted in _plain(proof.quote):
            return proof.model_copy(update={"quote": quote_of(quote, max_chars)})
    return None


def _answered(
    verdict: Verdict,
    facts: CustomerFacts,
    pages: Sequence[PageText],
    max_chars: int,
    rules: Sequence[BriefRule],
    today: date,
) -> list[RuleAnswer]:
    """The founder's rules this customer's own words answer."""
    proofs = {
        place: proof
        for place, given in enumerate(verdict.rules)
        if (
            proof := _read_proof(given.quote, facts, pages, max_chars)
            or _found_proof(given.quote, facts.customer, max_chars)
        )
        is not None
    }
    return answers_of(verdict.rules, rules, proofs, today=today)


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
    own_why: bool,
    signs: Sequence[str] = (),
) -> tuple[int, FoundCustomer]:
    """`own_why` is False when the model's sentence is not about this customer:
    the founder's product text, or the same for several customers."""
    customer = facts.customer
    if (buyer := _buyer(verdict, facts)) is not None:
        customer = customer.model_copy(
            update={"contact": customer.contact.model_copy(update={"buyer_id": buyer.person_id})}
        )
    proof = _read_proof(verdict.quote, facts, pages, max_chars)
    shown = proof is not None or _was_found_with(verdict.quote, customer)
    if not shown:
        # Nothing read backs the model's sentence, so it isn't shown either.
        return POSSIBLE, customer.model_copy(
            update={"why": _found_why(customer.why, customer, pages, None)}
        )
    [why] = clean_terms([verdict.why], limit=1, max_chars=MAX_WHY_CHARS) or [""]
    if why and _repeats_a_sign(why, signs, facts):
        why = ""
    changes: dict[str, object] = {}
    if not why:
        changes["why"] = _found_why(customer.why, customer, pages, proof)
    elif not own_why:
        changes["why"] = _found_why(_known_why(customer), customer, pages, proof)
    else:
        known = _known_why(customer)
        changes["why"] = f"{why.rstrip('.')}." + (f" {known}" if known else "")
    if proof is not None:
        changes["proof"] = [proof, *customer.proof][:max_proofs]
    fit = STRONG if verdict.fit.strip().casefold() == "strong" else POSSIBLE
    return fit, customer.model_copy(update=changes)


def _only_uses_a_tool(customer: FoundCustomer) -> bool:
    """All we know is a technology in its public code: no page says it does
    or needs anything the product is for."""
    return set(customer.found_by) == {GITHUB} and all(
        domain_of(proof.url) == GITHUB_SITE for proof in customer.proof
    )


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
    product: BriefProduct | None = None,
    founder_rules: Sequence[BriefRule] = (),
    today: date | None = None,
) -> tuple[list[FoundCustomer], Counter[str], int]:
    """(kept, removed by reason, how many the model gave no verdict for).
    Kept customers are ranked again: strong ones first, and within the same
    fit the earlier rank stands. Without `customer_types` no type is checked."""
    by_number: dict[int, Verdict] = {}
    for given in verdicts:
        by_number.setdefault(given.number, given)
    repeated = _given_twice(by_number.values())
    excluded = set(excluded_kinds)
    rules = type_rules(customer_types)
    removed: Counter[str] = Counter()
    kept: list[tuple[int, int, FoundCustomer]] = []
    missing = 0
    for facts in sent:
        verdict = by_number.get(facts.number)
        if verdict is None:
            missing += 1
            unchecked = facts.customer.model_copy(update={"checked": False})
            kept.append((UNCHECKED, unchecked.rank, unchecked))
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
        about = about_the_customer(verdict.why, facts.customer.name, product)
        own_why = (
            about is not None
            and _plain(verdict.why) not in repeated
            and not copies_product(about, product)
        )
        verdict = verdict.model_copy(update={"why": about or verdict.why})
        fit, customer = _kept(
            verdict,
            facts,
            pages.get(facts.number, []),
            max_quote_chars,
            max_proofs,
            own_why,
            rule.signs if rule else (),
        )
        if _only_uses_a_tool(customer):
            removed[REMOVED_NOT_A_FIT] += 1
            continue
        if founder_rules:
            answers = _answered(
                verdict,
                facts,
                pages.get(facts.number, []),
                max_quote_chars,
                founder_rules,
                today or date.today(),
            )
            customer = with_answers(customer, answers)
        if customer.kind in ("company", "place") and verdict.staff > 0:
            customer = customer.model_copy(update={"staff": verdict.staff})
        if fit == POSSIBLE and customer.kind == "company" and not facts.lines:
            fit = UNCHECKED  # nothing was read: after the ones that were
        kept.append((fit, customer.rank, customer))
    kept.sort(key=lambda entry: entry[:2])
    return (
        [c.model_copy(update={"rank": i + 1}) for i, (_, _, c) in enumerate(kept)],
        removed,
        missing,
    )
