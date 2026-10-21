"""Deterministic, conservative event classification (PR #7 Stage 3). No LLM.

A rule fires only if the company is established as the event's
participant (DESIGN.md section 5):

- first person - "we raised", "our CFO ... is stepping down" - which is
  only meaningful on the company's own site, and never inside quotation
  marks (a customer quoted on the company's site is not the company);
- named subject - a usable company alias at the start of the sentence
  ("Acme raises $40M", "Globex acquires Acme").

Everything else is refused: mentions ("Our customer Globex raised..."),
other subjects ("Globex raises..."), hypotheticals ("if we raise"),
negations (the patterns require the verb directly after the subject),
hearsay ("reportedly"), vague claims ("we raised awareness" - funding needs
an amount or a round; hiring needs a number; a product needs a name).
Text with event language but no established participant is reported as
such, never turned into a claim.

The rule id is stored with the evidence (`matched_rule`), so every signal
says exactly which rule produced it. Changing a rule means bumping
SIGNAL_CLASSIFIER_VERSION."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache

from app.domain.extraction import normalize_identity_text
from app.domain.signals import (
    MAX_COUNTERPARTY_CHARS,
    MAX_EXCERPT_CHARS,
    MAX_EXCERPTS_PER_SIGNAL,
    ClaimRole,
    DatePrecision,
    EventDate,
    EventDateBasis,
    EvidenceKind,
    InvalidSignalError,
    ParticipantBasis,
    PublishedAt,
    SignalType,
)
from app.signals.aliases import CompanyAliases
from app.signals.text import excerpt_around, sentences

# --- fragments ------------------------------------------------------------------


def _name(group: str) -> str:
    """A capitalized name of up to five words ("Globex", "Initech Labs",
    "Bank of Example")."""
    return (
        rf"(?P<{group}>[A-Z0-9][\w&.'’-]*"
        rf"(?:\s+(?:[A-Z0-9][\w&.'’-]*|of|and|&|for|de|la)){{0,4}})"
    )


_PERSON = (
    r"(?!(?i:former|ex|new|interim|acting|incoming|outgoing|chief|the|our|its|their)\b)"
    r"(?P<person>[A-Z][a-zà-ÿ'’-]+(?:\s+[A-Z]\.)?(?:\s+[A-Z][a-zà-ÿ'’-]+){1,2})"
)
_DEPT = r"[a-z&]+(?:\s+[a-z&]+){0,3}"
_TITLE = (
    r"(?P<title>(?i:chief\s+[a-z]+(?:\s+[a-z]+)?\s+officer|ceo|cto|cfo|coo|cpo|cro|cmo|ciso"
    r"|president|(?:senior\s+|executive\s+)?vice\s+president(?:\s+of\s+" + _DEPT + r")?"
    r"|svp(?:\s+of\s+" + _DEPT + r")?|evp(?:\s+of\s+" + _DEPT + r")?"
    r"|vp(?:\s+of\s+" + _DEPT + r")?|head\s+of\s+" + _DEPT + r"|general\s+counsel"
    r"|chair(?:man|woman|person)?))"
)
_ROUND = (
    r"(?P<round>(?i:(?:pre-?)?seed(?:\s+round)?|series\s+[a-h](?:\s+(?:extension|round))?"
    r"|growth\s+round|funding\s+round|round\s+of\s+funding|strategic\s+(?:investment|round)))"
)
_AMOUNT = (
    r"(?P<amount>(?:[$€£]\s?|(?i:usd|eur|gbp)\s)?\d[\d,.]*\s?(?i:k|m|mm|bn|b|million|billion)\b)"
    # Money raised *for* someone or something is fundraising, not financing.
    r"(?!\s+(?i:for|to\s+(?:help|support|benefit|fund)|towards?|in\s+(?:donations|aid|grants)))"
)
_COUNT = r"(?P<count>\d[\d,]*)"
_PLACE = r"(?P<place>[A-Z][\w'’-]+(?:(?:,\s+|\s+)[A-Z][\w'’-]+){0,2})"
_WE = r"\bwe(?:'ve|’ve| have|'re|’re| are)?\s+"
_CO = r"(?:,?\s+(?i:inc\.?|ltd\.?|llc))?(?:,\s+[^,]{1,60},)?"
# Case-insensitive so the domain label "acme" can match; the match must still
# be capitalized as a proper noun (checked in _match_sentence).
_ALIAS = "(?P<alias>(?i:{alias}))"

# Words before a match that make it something other than a statement of fact.
_HEDGE = re.compile(
    r"(?i:\b(?:if|whether|unless|would|could|might|should|hope[sd]?|hoping|rumou?r(?:s|ed)?"
    r"|reportedly|allegedly|plan(?:s|ned)?\s+to|intend(?:s|ed)?\s+to|expect(?:s|ed)?\s+to)\b)"
)
# A retrospective before a match: an old event recounted, not news.
_RETROSPECTIVE = re.compile(
    r"(?i:\b(?:last\s+year|years\s+ago|a\s+year\s+ago|previously|back\s+in|since\s+then)\b)"
)
# ...and after it: hearsay attached to the end of a headline or sentence.
_HEARSAY_AFTER = re.compile(
    r"(?i:\b(?:sources?\s+(?:say|says|said)|according\s+to|reportedly|allegedly"
    r"|reports?\s+(?:say|says|said)|report\s+(?:claims|suggests)|people\s+familiar"
    r"|rumou?r(?:s|ed)?)\b)"
)
# A first-person sentence that is someone else speaking: an attributed quote
# ("..., says Jane Doe") on a customer story or press page.
_ATTRIBUTED = re.compile(
    r"(?i:,\s*(?:says|said|explains|explained|notes|noted|adds|added|recalls)\s+[A-Z]"
    r"|\b(?:says|said)\s*$)"
)
# "we" who are a customer of the company: "since switching to Acme, we...".
_CUSTOMER_OF = (
    r"(?i:\b(?:switch(?:ing|ed)\s+to|mov(?:ing|ed)\s+to|with|using|thanks\s+to|via"
    r"|adopt(?:ing|ed)|chose|choosing|partnering\s+with)\s+(?:{alias})\b)"
)
_QUOTES = '"“”'
_NOT_A_NAME = frozenset(
    [
        "the",
        "a",
        "an",
        "our",
        "new",
        "today",
        "this",
        "that",
        "these",
        "it",
        "its",
        "we",
        "us",
        "their",
        "his",
        "her",
        "version",
        "support",
        # Prepositions and title words a title-case headline capitalizes.
        "by",
        "with",
        "from",
        "to",
        "for",
        "in",
        "on",
        "at",
        "former",
        "ex",
    ]
)
_EVENT_LANGUAGE = re.compile(
    r"(?i:\b(?:raises|raised|series\s+[a-h]|funding\s+round|acquires|acquired|acquisition"
    r"|appoints|steps\s+down|stepping\s+down|partners\s+with|partnership|launches|launched"
    r"|lays\s+off|laid\s+off|layoffs?|opens\s+(?:a\s+)?(?:new\s+)?office|is\s+hiring)\b)"
)


@dataclass(frozen=True)
class _Rule:
    id: str
    signal_type: SignalType
    role: ClaimRole | None
    pattern: str
    named: bool  # needs an alias; else first person
    requires_any: tuple[str, ...] = ()


# A name followed by one of these is a capability of someone else's product
# ("Kubernetes support", "Slack integration"), not a launched product.
_NOT_A_FEATURE = (
    r"(?![\w&.'’-])(?!\s+(?i:support|integrations?|compatibility|plugins?|connectors?|extensions?|apps?"
    r"|for|on|with|in)\b)"
)
_FP = False
_NAMED = True
FIRST_PERSON_RULES: tuple[_Rule, ...] = (
    _Rule(
        "funding.we_raised",
        SignalType.FUNDING,
        None,
        rf"(?i:{_WE}(?:just\s+)?(?:raised|closed|secured))\s+(?i:(?:a|an|our)\s+)?"
        rf"(?:{_AMOUNT}\s*)?(?i:(?:in|of)\s+)?(?:{_ROUND})?",
        _FP,
        ("amount", "round"),
    ),
    _Rule(
        "funding.announce_our_round",
        SignalType.FUNDING,
        None,
        rf"(?i:\bannounc(?:e|es|ed|ing)\s+our)\s+(?:{_AMOUNT}\s*)?{_ROUND}",
        _FP,
    ),
    _Rule(
        "acquisition.we_acquired",
        SignalType.ACQUISITION,
        ClaimRole.ACQUIRER,
        rf"(?i:{_WE}(?:acquired|agreed\s+to\s+acquire|(?:signed|entered\s+into)\s+an?\s+"
        rf"(?:definitive\s+)?agreement\s+to\s+acquire))\s+{_name('counterparty')}",
        _FP,
    ),
    _Rule(
        "acquisition.we_were_acquired",
        SignalType.ACQUISITION,
        ClaimRole.ACQUIRED,
        rf"(?i:{_WE}(?:been|being|agreed\s+to\s+be)\s+acquired\s+by)\s+{_name('counterparty')}",
        _FP,
    ),
    _Rule(
        "leadership.we_welcome",
        SignalType.LEADERSHIP_CHANGE,
        ClaimRole.JOINED,
        rf"(?i:\bwe(?:'re|’re| are)\s+(?:excited|thrilled|pleased|delighted|happy|proud)\s+to\s+"
        rf"(?:welcome|announce))\s+{_PERSON}\s*,?\s*(?i:(?:as|who\s+(?:has\s+)?joined\s+"
        rf"(?:us\s+)?as|who\s+joins\s+(?:us\s+)?as)\s+(?:our\s+)?(?:new\s+)?){_TITLE}",
        _FP,
    ),
    _Rule(
        "leadership.we_appointed",
        SignalType.LEADERSHIP_CHANGE,
        ClaimRole.JOINED,
        rf"(?i:{_WE}(?:appointed|hired|named|promoted))\s+{_PERSON}\s*,?\s*"
        rf"(?i:as\s+(?:our\s+)?(?:new\s+)?){_TITLE}",
        _FP,
    ),
    _Rule(
        "leadership.joined_us",
        SignalType.LEADERSHIP_CHANGE,
        ClaimRole.JOINED,
        rf"{_PERSON}\s+(?i:(?:has\s+)?(?:joined|joins)\s+us\s+as\s+(?:our\s+)?(?:new\s+)?){_TITLE}",
        _FP,
    ),
    _Rule(
        "leadership.our_officer_departs",
        SignalType.LEADERSHIP_CHANGE,
        ClaimRole.DEPARTED,
        rf"(?i:\bour\s+(?:(?:former|outgoing)\s+)?){_TITLE}\s*,?\s*{_PERSON}\s*,?\s*"
        rf"(?i:(?:is\s+|will\s+be\s+|has\s+been\s+)?(?:stepping\s+down|will\s+step\s+down"
        rf"|has\s+stepped\s+down|steps\s+down|is\s+leaving|will\s+leave|has\s+left|is\s+departing"
        rf"|is\s+retiring|will\s+retire))",
        _FP,
    ),
    _Rule(
        "leadership.steps_down_as_our",
        SignalType.LEADERSHIP_CHANGE,
        ClaimRole.DEPARTED,
        rf"{_PERSON}\s+(?i:(?:is\s+stepping|will\s+step|has\s+stepped|steps)\s+down\s+as\s+our\s+)"
        rf"{_TITLE}",
        _FP,
    ),
    _Rule(
        "hiring.we_are_hiring_n",
        SignalType.HIRING_ANNOUNCEMENT,
        None,
        rf"(?i:\bwe(?:'re|’re| are| will\s+be)\s+"
        rf"(?:hiring|looking\s+to\s+hire|planning\s+to\s+hire)"
        rf"|\bwe\s+(?:plan|expect|intend|aim)\s+to\s+(?:hire|add))\s+"
        rf"(?i:(?:more\s+than|over|at\s+least|another|up\s+to)\s+)?{_COUNT}\s+(?i:new\s+)?"
        rf"(?i:[a-z-]+\s+){{0,2}}(?i:people|employees|engineers|developers|hires|roles|positions"
        rf"|team\s+members|staff|[a-z-]+ers|[a-z-]+ists)\b",
        _FP,
    ),
    _Rule(
        "expansion.we_opened_office",
        SignalType.EXPANSION,
        None,
        rf"(?i:{_WE}(?:just\s+)?(?:opened|opening|launched|launching|established|establishing)\s+"
        rf"(?:a|an|our)\s+(?:new\s+|first\s+|second\s+)?(?:[a-z]+\s+)?(?:office|offices|hub"
        rf"|headquarters|cent(?:er|re))\s+in)\s+{_PLACE}",
        _FP,
    ),
    _Rule(
        "expansion.we_are_expanding",
        SignalType.EXPANSION,
        None,
        # "into" only: "expanded to Windows and Linux" is a platform, not a market.
        rf"(?i:\bwe(?:'re|’re| are|'ve|’ve| have)\s+(?:expanding|expanded)\s+into)"
        rf"\s+{_PLACE}",
        _FP,
    ),
    _Rule(
        "partnership.we_partnered",
        SignalType.PARTNERSHIP,
        None,
        rf"(?i:{_WE}(?:partnered|partnering|teamed\s+up)\s+with)\s+{_name('counterparty')}",
        _FP,
    ),
    _Rule(
        "partnership.announce_our_partnership",
        SignalType.PARTNERSHIP,
        None,
        rf"(?i:(?:\bannounc(?:e|es|ed|ing)\s+our|\bwe(?:'re|’re| are)\s+(?:excited|thrilled|pleased"
        rf"|proud|happy|delighted)\s+to\s+announce\s+(?:a|our))\s+(?:new\s+|strategic\s+)?"
        rf"partnership\s+with)\s+{_name('counterparty')}",
        _FP,
    ),
    _Rule(
        "product.we_launched",
        SignalType.PRODUCT_LAUNCH,
        None,
        rf"(?i:{_WE}(?:just\s+)?(?:launched|launching|released|releasing|introduced|introducing"
        rf"|unveiled|unveiling))\s+{_name('product')}{_NOT_A_FEATURE}",
        _FP,
    ),
    _Rule(
        "layoff.we_reduced",
        SignalType.LAYOFF,
        None,
        rf"(?i:{_WE}(?:made\s+the\s+(?:difficult|hard|painful)\s+decision\s+to\s+)?"
        rf"(?:lay(?:ing)?\s+off|laid\s+off|let\s+go\s+of|reduc(?:e|ed|ing)\s+(?:the\s+size\s+of\s+)?"
        rf"(?:our\s+)?(?:team|workforce|headcount|staff)"
        # Headcount must be the whole object ("reduced our workforce by
        # 10%"), not a modifier ("reduced staff turnover", "our team's time").
        rf"(?![\w'’-])(?=\s*(?:[.,;:!?)]|$)|\s+(?:by|to)\s)))",
        _FP,
    ),
)

_ACQUIRE_VERB = (
    r"(?i:acquires|acquired|has\s+acquired|to\s+acquire|agrees\s+to\s+acquire"
    r"|completes\s+(?:its\s+)?acquisition\s+of)"
)
_STAFF = r"(?i:staff|jobs|employees|workforce|roles|positions|people|workers)"
NAMED_RULES: tuple[_Rule, ...] = (
    _Rule(
        "funding.named_raises",
        SignalType.FUNDING,
        None,
        rf"^{_ALIAS}{_CO}\s+(?i:raises|raised|has\s+raised|closes|closed|secures|secured|lands"
        rf"|announces)\s+(?i:(?:a|an|its|new)\s+)?(?:{_AMOUNT}\s*)?(?i:(?:in|of)\s+)?(?:{_ROUND})?",
        _NAMED,
        ("amount", "round"),
    ),
    _Rule(
        "acquisition.named_acquires",
        SignalType.ACQUISITION,
        ClaimRole.ACQUIRER,
        rf"^{_ALIAS}{_CO}\s+{_ACQUIRE_VERB}\s+{_name('counterparty')}",
        _NAMED,
    ),
    _Rule(
        "acquisition.named_is_acquired",
        SignalType.ACQUISITION,
        ClaimRole.ACQUIRED,
        rf"^{_ALIAS}{_CO}\s+(?i:is\s+acquired|has\s+been\s+acquired|to\s+be\s+acquired|acquired)"
        rf"\s+(?i:by)\s+{_name('counterparty')}",
        _NAMED,
    ),
    _Rule(
        "acquisition.other_acquires_named",
        SignalType.ACQUISITION,
        ClaimRole.ACQUIRED,
        # The alias must be the whole object: not "Acme's analytics unit"
        # (a divestiture) or "Acme Health" (a longer, possibly other, name).
        rf"^{_name('counterparty')}\s+{_ACQUIRE_VERB}\s+{_ALIAS}"
        rf"(?=$|[,.;:!?]|\s+(?![A-Z])(?!(?i:unit|division|business|assets?|stake)\b))",
        _NAMED,
    ),
    _Rule(
        "leadership.named_appoints",
        SignalType.LEADERSHIP_CHANGE,
        ClaimRole.JOINED,
        rf"^{_ALIAS}{_CO}\s+(?i:appoints|names|hires|welcomes|taps)\s+{_PERSON}\s*,?\s*"
        rf"(?i:as\s+(?:its\s+)?(?:new\s+)?)?{_TITLE}",
        _NAMED,
    ),
    _Rule(
        "leadership.named_appoints_title_first",
        SignalType.LEADERSHIP_CHANGE,
        ClaimRole.JOINED,
        rf"^{_ALIAS}{_CO}\s+(?i:appoints|names|hires|taps)\s+(?i:new\s+)?{_TITLE}\s+{_PERSON}",
        _NAMED,
    ),
    _Rule(
        "leadership.named_officer_departs",
        SignalType.LEADERSHIP_CHANGE,
        ClaimRole.DEPARTED,
        rf"^{_ALIAS}{_CO}\s+{_TITLE}\s+{_PERSON}\s+(?i:to\s+step\s+down|steps\s+down"
        rf"|is\s+stepping\s+down|to\s+depart|departs|to\s+retire|retires)",
        _NAMED,
    ),
    _Rule(
        "hiring.named_to_hire_n",
        SignalType.HIRING_ANNOUNCEMENT,
        None,
        rf"^{_ALIAS}{_CO}\s+(?i:to\s+hire|will\s+hire|plans\s+to\s+hire|is\s+hiring|to\s+add)\s+"
        rf"(?i:(?:more\s+than|over|at\s+least|up\s+to)\s+)?{_COUNT}\b",
        _NAMED,
    ),
    _Rule(
        "expansion.named_opens_office",
        SignalType.EXPANSION,
        None,
        rf"^{_ALIAS}{_CO}\s+(?i:opens|launches|establishes)\s+(?i:(?:a|an|its)\s+)?"
        rf"(?i:(?:new|first|second)\s+)?(?i:[a-z]+\s+)?(?i:office|hub|headquarters|cent(?:er|re))"
        rf"\s+(?i:in)\s+{_PLACE}",
        _NAMED,
    ),
    _Rule(
        "expansion.named_expands",
        SignalType.EXPANSION,
        None,
        rf"^{_ALIAS}{_CO}\s+(?i:expands\s+(?:into|to))\s+{_PLACE}",
        _NAMED,
    ),
    _Rule(
        "partnership.named_partners",
        SignalType.PARTNERSHIP,
        None,
        rf"^{_ALIAS}{_CO}\s+(?i:partners|teams\s+up|announces\s+(?:a\s+)?(?:strategic\s+)?"
        rf"partnership)\s+(?i:with)\s+{_name('counterparty')}",
        _NAMED,
    ),
    _Rule(
        "partnership.named_and_other",
        SignalType.PARTNERSHIP,
        None,
        rf"^{_ALIAS}\s+(?i:and)\s+{_name('counterparty')}\s+(?i:announce|form|enter)\s+"
        rf"(?i:(?:a|into\s+a)\s+)?(?i:(?:strategic|new)\s+)?(?i:partnership)",
        _NAMED,
    ),
    _Rule(
        "product.named_launches",
        SignalType.PRODUCT_LAUNCH,
        None,
        rf"^{_ALIAS}{_CO}\s+(?i:launches|unveils|introduces|releases|debuts"
        rf"|announces\s+the\s+launch\s+of)\s+{_name('product')}",
        _NAMED,
    ),
    _Rule(
        "layoff.named_lays_off",
        SignalType.LAYOFF,
        None,
        rf"^{_ALIAS}{_CO}\s+(?i:lays\s+off|laid\s+off|to\s+lay\s+off|is\s+laying\s+off)\b",
        _NAMED,
    ),
    _Rule(
        # "cuts" alone is not a layoff ("Acme cuts prices"): staff is required.
        "layoff.named_cuts_staff",
        SignalType.LAYOFF,
        None,
        rf"^{_ALIAS}{_CO}\s+(?i:cuts|to\s+cut|slashes|reduces)\s+(?i:its\s+)?"
        rf"(?:(?i:about|approximately|nearly|roughly|around)\s+)?(?:\d[\d,]*%?\s+(?i:of\s+(?:its\s+)?)?)?"
        rf"{_STAFF}\b(?!\s+(?i:costs?|spending|expenses|budget|hours|benefits|pay|salaries))",
        _NAMED,
    ),
)

# --- event dates ---------------------------------------------------------------------

_MONTHS = {
    name: index
    for index, names in enumerate(
        [
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ],
        start=1,
    )
    for name in names
}
_MONTH = r"(?P<month>" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?"
_ON_DAY = re.compile(
    rf"(?i:\bon\s+{_MONTH}\s+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?,?\s+(?P<year>(?:19|20)\d{{2}}))"
)
_IN_MONTH = re.compile(rf"(?i:\bin\s+{_MONTH}\s+(?P<year>(?:19|20)\d{{2}}))")
# A bare year ("in 2020"), checked after day and month dates.
_IN_YEAR = re.compile(r"(?i:\bin\s+(?P<year>(?:19|20)\d{2})\b)")
_TODAY = re.compile(r"(?i:\btoday\b)")
_YESTERDAY = re.compile(r"(?i:\byesterday\b)")


@dataclass(frozen=True)
class TextBlock:
    kind: EvidenceKind
    text: str


@dataclass(frozen=True)
class ClaimMatch:
    signal_type: SignalType
    role: ClaimRole | None
    claim_subject: str
    counterparty: str | None
    basis: ParticipantBasis
    matched_alias: str | None
    excerpts: tuple[tuple[EvidenceKind, str, str], ...]  # (kind, text, rule id)
    event_date: EventDate | None


@dataclass(frozen=True)
class Classification:
    claims: list[ClaimMatch]
    # Event language was present, but no rule established the company as
    # the participant (a mention, another subject, a hedge).
    participant_not_established: bool


def classify(
    blocks: list[TextBlock],
    *,
    aliases: CompanyAliases,
    first_party: bool,
    published_at: PublishedAt | None,
) -> Classification:
    found: dict[tuple, ClaimMatch] = {}
    event_language = False
    for block in blocks:
        for sentence in sentences(block.text):
            if _EVENT_LANGUAGE.search(sentence):
                event_language = True
            for match in _match_sentence(sentence, block.kind, aliases, first_party, published_at):
                key = (match.signal_type, match.role, normalize_identity_text(match.claim_subject))
                existing = found.get(key)
                if existing is None:
                    found[key] = match
                else:
                    found[key] = _merge(existing, match)
    claims = list(found.values())
    return Classification(claims=claims, participant_not_established=event_language and not claims)


def _merge(existing: ClaimMatch, new: ClaimMatch) -> ClaimMatch:
    """Keep the first match; add a second distinct excerpt (at most two),
    and an event date if the first had none."""
    excerpts = existing.excerpts
    if len(excerpts) < MAX_EXCERPTS_PER_SIGNAL and new.excerpts[0][1] not in {
        e[1] for e in excerpts
    }:
        excerpts = (*excerpts, new.excerpts[0])
    return ClaimMatch(
        signal_type=existing.signal_type,
        role=existing.role,
        claim_subject=existing.claim_subject,
        counterparty=existing.counterparty,
        basis=existing.basis,
        matched_alias=existing.matched_alias,
        excerpts=excerpts,
        event_date=existing.event_date or new.event_date,
    )


def _match_sentence(
    sentence: str,
    kind: EvidenceKind,
    aliases: CompanyAliases,
    first_party: bool,
    published_at: PublishedAt | None,
) -> list[ClaimMatch]:
    matches: list[ClaimMatch] = []
    if first_party:
        spoken_by_other = _ATTRIBUTED.search(sentence) or any(
            _compiled(_CUSTOMER_OF.replace("{alias}", re.escape(name))).search(sentence)
            for name in aliases.usable
        )
        for rule in FIRST_PERSON_RULES:
            found = None if spoken_by_other else _compiled(rule.pattern).search(sentence)
            if (
                found
                and not _hedged(sentence, found.start())
                and not _hearsay_after(sentence, found.end())
                and not _quoted(sentence, found.start())
            ):
                claim = _claim(rule, found, sentence, kind, None, aliases, published_at)
                if claim:
                    matches.append(claim)
    for rule in NAMED_RULES:
        for name in aliases.usable:  # longest first
            found = _compiled(rule.pattern.replace("{alias}", re.escape(name))).search(sentence)
            if not found or not found.group("alias")[0].isupper():
                continue
            if _hearsay_after(sentence, found.end()):
                break
            claim = _claim(rule, found, sentence, kind, found.group("alias"), aliases, published_at)
            if claim:
                matches.append(claim)
                break
    return matches


def _claim(
    rule: _Rule,
    found: re.Match[str],
    sentence: str,
    kind: EvidenceKind,
    alias: str | None,
    aliases: CompanyAliases,
    published_at: PublishedAt | None,
) -> ClaimMatch | None:
    groups = {key: value for key, value in found.groupdict().items() if value}
    if rule.requires_any and not any(groups.get(name) for name in rule.requires_any):
        return None
    counterparty = _clean_name(groups.get("counterparty"))
    product = _clean_name(groups.get("product"))
    if "counterparty" in found.groupdict() and (
        counterparty is None or aliases.matches(counterparty)
    ):
        return None  # no real other party, or the company itself
    if "product" in found.groupdict() and product is None:
        return None
    subject = _subject(rule.signal_type, groups, counterparty, product)
    excerpt = excerpt_around(sentence, found.start(), found.end(), MAX_EXCERPT_CHARS)
    return ClaimMatch(
        signal_type=rule.signal_type,
        role=rule.role,
        claim_subject=subject[:200],
        counterparty=counterparty if rule.signal_type in _HAS_COUNTERPARTY else None,
        basis=ParticipantBasis.NAMED_SUBJECT
        if rule.named
        else ParticipantBasis.FIRST_PERSON_STATEMENT,
        matched_alias=alias,
        excerpts=((kind, excerpt, rule.id),),
        event_date=_event_date(sentence, published_at),
    )


_HAS_COUNTERPARTY = frozenset({SignalType.ACQUISITION, SignalType.PARTNERSHIP})


def _subject(
    signal_type: SignalType, groups: dict[str, str], counterparty: str | None, product: str | None
) -> str:
    if signal_type is SignalType.FUNDING:
        return " ".join((groups.get("round") or groups.get("amount") or "").split()).lower()
    if signal_type in _HAS_COUNTERPARTY:
        return counterparty or ""
    if signal_type is SignalType.LEADERSHIP_CHANGE:
        return groups.get("person", "")
    if signal_type is SignalType.HIRING_ANNOUNCEMENT:
        return groups.get("count", "").replace(",", "")
    if signal_type is SignalType.EXPANSION:
        return groups.get("place", "")
    if signal_type is SignalType.PRODUCT_LAUNCH:
        return product or ""
    return ""


def _clean_name(raw: str | None) -> str | None:
    if not raw:
        return None
    words = raw.strip(" ,.;:!?'’\"").split()
    while words and words[-1].lower() in {"of", "and", "&", "for", "de", "la"}:
        words.pop()
    if not words or words[0].lower() in _NOT_A_NAME:
        return None
    if not any(char.isalpha() for char in words[0]):
        return None  # "100+ capabilities": a count, not a name
    name = " ".join(words).strip(" ,.;:!?'’\"")
    return name[:MAX_COUNTERPARTY_CHARS] or None


def _hedged(sentence: str, start: int) -> bool:
    before = sentence[:start]
    return bool(_HEDGE.search(before) or _RETROSPECTIVE.search(before))


def _hearsay_after(sentence: str, end: int) -> bool:
    return bool(_HEARSAY_AFTER.search(sentence[end:]))


def _quoted(sentence: str, start: int) -> bool:
    """Inside quotation marks: someone else's words, not the publisher's."""
    return sum(sentence[:start].count(mark) for mark in _QUOTES) % 2 == 1


def _event_date(sentence: str, published_at: PublishedAt | None) -> EventDate | None:
    """A date stated in the same sentence, else "today"/"yesterday" relative
    to a real publication date, else None - never the publication date on
    its own."""
    try:
        on_day = _ON_DAY.search(sentence)
        if on_day:
            return EventDate(
                date(int(on_day["year"]), _MONTHS[on_day["month"].lower()], int(on_day["day"])),
                DatePrecision.DAY,
                EventDateBasis.EXPLICIT_IN_TEXT,
                on_day.group(0),
            )
        in_month = _IN_MONTH.search(sentence)
        if in_month:
            return EventDate(
                date(int(in_month["year"]), _MONTHS[in_month["month"].lower()], 1),
                DatePrecision.MONTH,
                EventDateBasis.EXPLICIT_IN_TEXT,
                in_month.group(0),
            )
        in_year = _IN_YEAR.search(sentence)
        if in_year:
            return EventDate(
                date(int(in_year["year"]), 1, 1),
                DatePrecision.YEAR,
                EventDateBasis.EXPLICIT_IN_TEXT,
                in_year.group(0),
            )
    except (ValueError, InvalidSignalError):
        return None  # "on February 30, 2026": no date rather than a wrong one
    if published_at is None:
        return None
    for pattern, back in ((_TODAY, 0), (_YESTERDAY, 1)):
        relative = pattern.search(sentence)
        if relative:
            return EventDate(
                published_at.utc_date - timedelta(days=back),
                DatePrecision.DAY,
                EventDateBasis.RELATIVE_TO_PUBLICATION,
                relative.group(0),
            )
    return None


@lru_cache(maxsize=512)
def _compiled(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern)
