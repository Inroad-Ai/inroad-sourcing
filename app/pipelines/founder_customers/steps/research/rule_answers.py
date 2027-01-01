"""The founder's own rules, answered from what was read (step 6). The model
points at the words; code keeps an answer only when those exact words were in
front of it, and, for a rule about time, only when they carry a date inside
it. No words, no answer: the founder is told to look for themselves. Pure."""

from __future__ import annotations

import calendar
import re
from collections.abc import Iterable, Sequence
from datetime import date, timedelta
from typing import Literal

from app.pipelines.founder_customers.schemas.customer_search import (
    BriefRule,
    FoundCustomer,
    Proof,
    RuleAnswer,
)
from app.pipelines.founder_customers.schemas.verdicts import RuleVerdict

ANSWERS: dict[str, Literal["yes", "no"]] = {"yes": "yes", "no": "no"}

_MONTHS = {
    name.casefold(): number
    for names in (calendar.month_name, calendar.month_abbr)
    for number, name in enumerate(names)
    if name
}
_MONTH = "|".join(sorted(_MONTHS, key=len, reverse=True))
_ISO = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_DAY_FIRST = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH})\.?,?\s+(20\d{{2}})\b", re.I)
_MONTH_FIRST = re.compile(rf"\b({_MONTH})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(20\d{{2}})\b", re.I)
_MONTH_ONLY = re.compile(rf"\b({_MONTH})\.?,?\s+(20\d{{2}})\b", re.I)


def _day(year: str, month: int, day: str) -> date | None:
    try:
        return date(int(year), month, int(day))
    except ValueError:
        return None


def dates_in(text: str) -> list[date]:
    """Every full date in the words. A month without a day counts as its last
    day, the kindest reading of it."""
    found = [_day(y, int(m), d) for y, m, d in _ISO.findall(text) if 1 <= int(m) <= 12]
    found += [_day(y, _MONTHS[m.casefold()], d) for d, m, y in _DAY_FIRST.findall(text)]
    found += [_day(y, _MONTHS[m.casefold()], d) for m, d, y in _MONTH_FIRST.findall(text)]
    # A day already read above is not also a whole month.
    rest = _MONTH_FIRST.sub(" ", _DAY_FIRST.sub(" ", text))
    for name, year in _MONTH_ONLY.findall(rest):
        month = _MONTHS[name.casefold()]
        found.append(date(int(year), month, calendar.monthrange(int(year), month)[1]))
    return [day for day in found if day is not None]


def _recent(text: str, today: date, within_days: int) -> date | None:
    """The newest date in the words that is neither too old nor still to come."""
    this_month_ends = today.replace(day=calendar.monthrange(today.year, today.month)[1])
    days = [d for d in dates_in(text) if today - timedelta(days=within_days) <= d]
    days = [min(d, today) for d in days if d <= this_month_ends]
    return max(days, default=None)


def answers_of(
    given: Iterable[RuleVerdict],
    rules: Sequence[BriefRule],
    proofs: dict[int, Proof],
    *,
    today: date,
) -> list[RuleAnswer]:
    """`proofs` are the quotes that were really read, by their place in
    `given`. The first answer to a rule stands."""
    answers: dict[str, RuleAnswer] = {}
    for place, verdict in enumerate(given):
        proof = proofs.get(place)
        said = ANSWERS.get(verdict.answer.strip().casefold())
        if proof is None or said is None or not 1 <= verdict.rule <= len(rules):
            continue
        rule = rules[verdict.rule - 1]
        when = None
        if rule.within_days is not None:
            when = _recent(proof.quote, today, rule.within_days)
            # An old date, or none, never proves that nothing newer was said.
            if said == "no" or when is None:
                continue
        answers.setdefault(
            rule.id,
            RuleAnswer(
                id=rule.id,
                answer=said,
                quote=proof.quote,
                url=proof.url,
                date=when.isoformat() if when else None,
            ),
        )
    return list(answers.values())


def with_answers(customer: FoundCustomer, answers: list[RuleAnswer]) -> FoundCustomer:
    return customer.model_copy(update={"rules": answers}) if answers else customer
