"""Small, pure, defensive coercion helpers shared by every provider
adapter. Provider payloads are untrusted: every value is type-checked,
length-bounded and stripped of control characters and lone surrogates
(which UTF-8 cannot encode, so one would otherwise make the database reject
the whole board's write) before it can reach a NormalizedJob. Timestamps are
normalized to UTC inside a fixed year range for the same reason. Nothing
here touches the network or the database."""

from __future__ import annotations

import hashlib
import html
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

from app.domain.job_board import EmploymentType, NormalizedJob, WorkplaceType
from app.utils.countries import country_code

MAX_TITLE_CHARS = 300
MAX_URL_CHARS = 2048
MAX_LOCATIONS = 20
MAX_LOCATION_CHARS = 200
MAX_SHORT_TEXT_CHARS = 200
MAX_DESCRIPTION_CHARS = 20_000
MAX_LINKS = 30
_HREF = re.compile(r"""href\s*=\s*["'](https?://[^"'\s<>]+)""", re.IGNORECASE)
# Bound the HTML handed to the parser, not just its output: parsing cost
# scales with input size.
_MAX_HTML_INPUT_CHARS = 200_000

# Timestamps outside this (UTC) range are treated as garbage and dropped:
# no ATS posting predates 1990, and 2100 leaves room for scheduled dates.
# Anything that cannot be converted to UTC at all (e.g. year 1 at +14:00)
# is dropped too, rather than failing the database write for the whole board.
MIN_TIMESTAMP_YEAR = 1990
MAX_TIMESTAMP_YEAR = 2100

_BLOCK_TAGS = frozenset({"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol"})
# Content of these is never text: it is not rendered, and a script could
# otherwise leak into a description.
_SKIPPED_TAGS = frozenset({"script", "style"})
# Control characters plus lone UTF-16 surrogates (valid in JSON text, but
# not encodable as UTF-8).
_UNSAFE_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]")
_WHITESPACE = re.compile(r"[ \t\r\f\v]+")
_BLANK_LINES = re.compile(r"\n{3,}")
_EXTERNAL_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_NON_ALNUM = re.compile(r"[^a-z0-9]")

_EMPLOYMENT_TYPES = {
    "fulltime": EmploymentType.FULL_TIME,
    "parttime": EmploymentType.PART_TIME,
    "contract": EmploymentType.CONTRACT,
    "contractor": EmploymentType.CONTRACT,
    "intern": EmploymentType.INTERN,
    "internship": EmploymentType.INTERN,
    "temporary": EmploymentType.TEMPORARY,
    "temp": EmploymentType.TEMPORARY,
}
_WORKPLACE_TYPES = {
    "remote": WorkplaceType.REMOTE,
    "onsite": WorkplaceType.ONSITE,
    "hybrid": WorkplaceType.HYBRID,
    "unspecified": WorkplaceType.UNSPECIFIED,
}


def clean_str(value: Any, *, max_chars: int) -> str | None:
    """Stripped, control-character-free, truncated text, or None."""
    if not isinstance(value, str):
        return None
    text = _UNSAFE_CHARS.sub("", value).strip()
    return text[:max_chars] or None


@dataclass
class TextBudget:
    """How much HTML one scan may feed the parser in total. Each description
    is already capped on its own, but a board of 2,000 of them is not: this
    is the bound on the CPU a hostile or merely huge board can cost (the
    parse is synchronous, so the scan deadline cannot interrupt it). A
    description that does not fit is dropped - the job is still ingested -
    and counted in `skipped`."""

    remaining: int
    skipped: int = 0

    def take(self, chars: int) -> bool:
        if chars > self.remaining:
            self.skipped += 1
            return False
        self.remaining -= chars
        return True


def html_to_text(
    value: Any, *, max_chars: int = MAX_DESCRIPTION_CHARS, budget: TextBudget | None = None
) -> str | None:
    """Plain text from provider-supplied HTML (or plain text). Nothing is
    executed or fetched; input size is capped per description, and HTML is
    additionally charged against `budget` when one is given. None covers
    both "nothing there" and "over budget" - use `describe` to tell them
    apart."""
    return describe(value, max_chars=max_chars, budget=budget)[0]


def unescape_markup(value: Any) -> Any:
    """Undo one level of HTML-entity escaping when `value` is escaped markup.

    Greenhouse sends a job's `content` as escaped HTML ("&lt;p&gt;Hello
    &amp;amp; ..."): there is no literal "<", so without this it is treated as
    plain text and the tags survive into the stored description (observed on
    100% of 1,858 entries across three real boards). "Escaped markup" is
    deliberately narrow - it has "&lt;" and no literal "<" - so real HTML
    that merely mentions "&lt;" in its text, and plain text, are left alone.
    Non-strings pass through."""
    if isinstance(value, str) and "&lt;" in value and "<" not in value:
        return html.unescape(value)
    return value


def describe(
    value: Any, *, max_chars: int = MAX_DESCRIPTION_CHARS, budget: TextBudget | None = None
) -> tuple[str | None, bool]:
    """(text, skipped). `skipped` is True only when the provider sent HTML
    that was not read because `budget` ran out: the description exists but
    its content is unknown, which is a different fact from (None, False),
    "the provider has no description"."""
    if not isinstance(value, str) or not value.strip():
        return None, False
    raw = value[:_MAX_HTML_INPUT_CHARS]
    if "<" in raw:
        if budget is not None and not budget.take(len(raw)):
            return None, True
        raw = _extract_text(raw)
    text = _UNSAFE_CHARS.sub("", raw)
    text = "\n".join(_WHITESPACE.sub(" ", line).strip() for line in text.splitlines())
    text = _BLANK_LINES.sub("\n\n", text).strip()
    return text[:max_chars] or None, False


class _TextExtractor(HTMLParser):
    """Single-pass text extraction: paragraph/line structure kept as
    newlines, inline elements left joined to their neighbours, script and
    style dropped. Streaming and tree-free, so cost is linear in the input
    however deeply it is nested - building a document tree is what made the
    previous implementation quadratic on nested markup."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0
        self._at_line_start = True

    def text(self) -> str:
        return "".join(self._parts)

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in _SKIPPED_TAGS:
            self._skip_depth += 1
        elif tag == "br":
            self._emit("\n")
        elif tag in _BLOCK_TAGS:
            self._block_break()

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in _BLOCK_TAGS:
            self._block_break()

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._emit(data)

    def _emit(self, text: str) -> None:
        if text:
            self._parts.append(text)
            self._at_line_start = text.endswith("\n")

    def _block_break(self) -> None:
        """A line break between blocks, but never a blank line: nested or
        adjacent blocks (</li></ul>) would otherwise stack up newlines. An
        explicit <br> always emits, so deliberate blank lines survive."""
        if not self._at_line_start:
            self._emit("\n")


def _extract_text(raw: str) -> str:
    extractor = _TextExtractor()
    extractor.feed(raw)
    extractor.close()
    return extractor.text()


def coerce_external_id(value: Any) -> str | None:
    """A provider's job id as a bounded, safe string. Accepts str or int
    (never bool) and rejects anything outside a conservative charset."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        value = str(value)
    if isinstance(value, str) and _EXTERNAL_ID.match(value):
        return value
    return None


def safe_url(value: Any) -> str | None:
    """An http(s) URL with a host and no credentials. The URL is stored as
    inert data and never fetched by this service."""
    text = clean_str(value, max_chars=MAX_URL_CHARS + 1)
    if text is None or len(text) > MAX_URL_CHARS:
        return None
    try:
        parts = urlsplit(text)
    except ValueError:  # e.g. an unbalanced IPv6 bracket: "http://[::1"
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.username or parts.password:
        return None
    return text


def _bounded_utc(value: datetime) -> datetime | None:
    """`value` as UTC, or None if it cannot be converted or falls outside
    MIN_TIMESTAMP_YEAR..MAX_TIMESTAMP_YEAR (see their comment)."""
    try:
        utc = value.astimezone(UTC)
    except (OverflowError, ValueError, OSError):
        return None
    return utc if MIN_TIMESTAMP_YEAR <= utc.year <= MAX_TIMESTAMP_YEAR else None


def parse_iso_datetime(value: Any) -> datetime | None:
    """An ISO-8601 timestamp as bounded UTC; a naive one is read as UTC."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return _bounded_utc(parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC))


def parse_epoch_millis(value: Any) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return _bounded_utc(datetime.fromtimestamp(value / 1000, tz=UTC))
    except (OverflowError, OSError, ValueError):
        return None


def clean_locations(values: Iterable[Any]) -> tuple[str, ...]:
    """Distinct, order-preserving, bounded locations."""
    seen: dict[str, None] = {}
    for value in values:
        location = clean_str(value, max_chars=MAX_LOCATION_CHARS)
        if location is not None:
            seen.setdefault(location)
        if len(seen) >= MAX_LOCATIONS:
            break
    return tuple(seen)


def _enum_key(value: Any) -> str | None:
    return _NON_ALNUM.sub("", value.lower()) if isinstance(value, str) else None


def employment_type(value: Any) -> EmploymentType | None:
    return _EMPLOYMENT_TYPES.get(_enum_key(value) or "")


def workplace_type(value: Any) -> WorkplaceType | None:
    return _WORKPLACE_TYPES.get(_enum_key(value) or "")


def build_job(
    *,
    external_id: str,
    title: Any,
    source_url: Any,
    locations: Iterable[Any] = (),
    workplace: WorkplaceType | None = None,
    department: Any = None,
    employment: EmploymentType | None = None,
    posted_at: datetime | None = None,
    provider_updated_at: datetime | None = None,
    description: Any = None,
    text_budget: TextBudget | None = None,
    country: Any = None,
    link_html: Iterable[Any] = (),
) -> NormalizedJob | None:
    """Assembles a NormalizedJob from already-extracted provider fields, or
    None when a required field (title, source_url) is unusable - the caller
    treats that as a malformed entry. The single place the contract's
    bounds and the content hash are applied, so adapters stay declarative."""
    clean_title = clean_str(title, max_chars=MAX_TITLE_CHARS)
    url = safe_url(source_url)
    if clean_title is None or url is None:
        return None

    description_text, description_skipped = describe(description, budget=text_budget)
    clean = clean_locations(locations)
    fields: dict[str, Any] = {
        "title": clean_title,
        "source_url": url,
        "locations": clean,
        "country": country_code(country) or next(filter(None, map(country_code, clean)), None),
        "workplace_type": workplace,
        "department": clean_str(department, max_chars=MAX_SHORT_TEXT_CHARS),
        "employment_type": employment,
        "posted_at": posted_at,
        "provider_updated_at": provider_updated_at,
        "description_text": description_text,
    }
    return NormalizedJob(
        external_id=external_id,
        content_hash=_content_hash(fields),
        description_skipped=description_skipped,
        links=description_links(link_html),
        **fields,
    )


def description_links(values: Iterable[Any]) -> tuple[str, ...]:
    """Distinct absolute hrefs from provider HTML, bounded. Read as text,
    never fetched."""
    seen: dict[str, None] = {}
    for value in values:
        if not isinstance(value, str):
            continue
        for href in _HREF.findall(value[:MAX_DESCRIPTION_CHARS]):
            url = safe_url(html.unescape(href))
            if url is not None:
                seen.setdefault(url)
            if len(seen) >= MAX_LINKS:
                return tuple(seen)
    return tuple(seen)


def _content_hash(fields: dict[str, Any]) -> str:
    canonical = json.dumps(fields, sort_keys=True, default=_json_default)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, tuple):
        return list(value)
    return str(value)
