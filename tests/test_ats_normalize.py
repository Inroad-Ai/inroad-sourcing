from __future__ import annotations

import json
import time
from datetime import UTC, datetime

import pytest

from app.ats import normalize
from app.domain.job_board import EmploymentType, WorkplaceType


def test_clean_str_strips_control_chars_and_truncates():
    assert normalize.clean_str("  hi\x00 there\x07 ", max_chars=100) == "hi there"
    assert normalize.clean_str("abcdef", max_chars=3) == "abc"
    assert normalize.clean_str("   ", max_chars=10) is None
    assert normalize.clean_str(123, max_chars=10) is None


def test_html_to_text_strips_markup_and_scripts_inertly():
    text = normalize.html_to_text("<p>Hello <b>world</b></p><script>alert(1)</script>")
    assert text is not None
    assert "Hello world" in text
    assert "<" not in text


def test_html_to_text_bounds_input_and_output():
    huge = "<p>" + "x" * 1_000_000 + "</p>"
    text = normalize.html_to_text(huge, max_chars=500)
    assert text is not None and len(text) == 500


@pytest.mark.parametrize(
    ("value", "expected"),
    [(5, "5"), ("abc-123", "abc-123"), (True, None), ("a b", None), ("", None), (None, None)],
)
def test_coerce_external_id(value, expected):
    assert normalize.coerce_external_id(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "javascript:alert(1)",
        "data:text/html,x",
        "https://user:pw@x.com/",
        "/relative/path",
        "https://" + "a" * 2100 + ".com",
        None,
    ],
)
def test_safe_url_rejects_unsafe_values(value):
    assert normalize.safe_url(value) is None


def test_safe_url_accepts_https_and_http():
    assert normalize.safe_url("https://acme.com/jobs/1") == "https://acme.com/jobs/1"
    assert normalize.safe_url("http://acme.com/jobs/1") == "http://acme.com/jobs/1"


def test_datetime_parsing():
    assert normalize.parse_iso_datetime("2026-01-02T03:04:05Z") == datetime(
        2026, 1, 2, 3, 4, 5, tzinfo=UTC
    )
    assert normalize.parse_iso_datetime("2026-01-02T03:04:05").tzinfo is UTC
    assert normalize.parse_iso_datetime("garbage") is None
    assert normalize.parse_epoch_millis(1767268800000) == datetime(2026, 1, 1, 12, tzinfo=UTC)
    assert normalize.parse_epoch_millis(10**30) is None
    assert normalize.parse_epoch_millis(True) is None


def test_enum_mapping_is_forgiving_but_closed():
    assert normalize.employment_type("Full-time") is EmploymentType.FULL_TIME
    assert normalize.employment_type("FullTime") is EmploymentType.FULL_TIME
    assert normalize.employment_type("Seasonal") is None
    assert normalize.workplace_type("On-site") is WorkplaceType.ONSITE
    assert normalize.workplace_type("???") is None


def test_clean_locations_dedupes_and_bounds():
    assert normalize.clean_locations(["A", "A", " B ", None, 3]) == ("A", "B")
    assert len(normalize.clean_locations(str(i) for i in range(100))) == normalize.MAX_LOCATIONS


def test_build_job_requires_title_and_usable_url():
    assert normalize.build_job(external_id="1", title=None, source_url="https://x.com/1") is None
    assert normalize.build_job(external_id="1", title="T", source_url="javascript:x") is None


def test_content_hash_tracks_content_only():
    first = normalize.build_job(external_id="1", title="T", source_url="https://x.com/1")
    same = normalize.build_job(external_id="1", title="T", source_url="https://x.com/1")
    changed = normalize.build_job(external_id="1", title="T2", source_url="https://x.com/1")
    assert first and same and changed
    assert first.content_hash == same.content_hash
    assert first.content_hash != changed.content_hash


# --- HTML extraction (linear, tree-free) -------------------------------------


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("Hello <b>wor</b>ld", "Hello world"),  # inline elements stay joined
        ("<p>First</p><p>Second</p>", "First\nSecond"),  # blocks split lines
        ("one<br>two<br/>three", "one\ntwo\nthree"),
        ("<ul><li>a</li><li>b</li></ul>", "a\nb"),
        ("<p>Fish &amp; chips &lt;3 &#169;</p>", "Fish & chips <3 \u00a9"),
        ("<style>p{color:red}</style><p>shown</p>", "shown"),
        ("<p>ok</p><script>alert(1)</script><p>after</p>", "ok\nafter"),
        ("<!-- hidden -->visible", "visible"),
        ("<p>  lots   of \t space </p>", "lots of space"),
        ("<p>a</p><p></p><p></p><p></p><p>b</p>", "a\nb"),  # adjacent blocks never stack
        ("a<br><br><br><br>b", "a\n\nb"),  # deliberate blank lines collapse to one
        ("plain text, no markup", "plain text, no markup"),
        ("3 < 5 and 7 > 2", "3 < 5 and 7 > 2"),  # a bare '<' is text, not a tag
        ("<script>never closed and everything after", None),  # swallowed, not leaked
    ],
)
def test_html_to_text_normalization(html, expected):
    assert normalize.html_to_text(html) == expected


def test_html_to_text_is_linear_on_deeply_nested_markup():
    """The old BeautifulSoup tree took ~17s on a 200 KB string like this."""
    started = time.perf_counter()
    text = normalize.html_to_text("<div>" * 30_000 + "deep" + "</div>" * 30_000)
    assert time.perf_counter() - started < 2.0
    assert text == "deep"


@pytest.mark.parametrize(
    "html",
    [
        "<!--" * 50_000,
        "<![CDATA[" * 22_000,
        "<?" * 100_000,
        "<" * 200_000,
        "<a " + "x='" * 60_000,
        "<x" * 100_000,
        "</" * 100_000,
        "<script>" + "x" * 190_000,
        "<p>" + "&amp;" * 40_000,
    ],
)
def test_html_to_text_stays_fast_on_pathological_markup(html):
    started = time.perf_counter()
    normalize.html_to_text(html)
    assert time.perf_counter() - started < 2.0


def test_html_input_is_capped_per_description():
    text = normalize.html_to_text("<p>x</p>" * 1_000_000, max_chars=50_000)
    # 200k characters of input is at most ~25k paragraphs.
    assert text is not None and text.count("x") <= normalize._MAX_HTML_INPUT_CHARS // len(
        "<p>x</p>"
    )


def test_text_budget_charges_html_but_not_plain_text():
    budget = normalize.TextBudget(remaining=100)
    assert normalize.html_to_text("plain " * 1_000, budget=budget) is not None
    assert budget.remaining == 100  # plain text is never parsed, so never charged

    assert normalize.html_to_text("<p>" + "a" * 60 + "</p>", budget=budget) is not None
    assert budget.remaining < 100

    assert normalize.html_to_text("<p>" + "b" * 90 + "</p>", budget=budget) is None
    assert budget.skipped == 1


def test_a_description_that_does_not_fit_the_budget_does_not_drop_the_job():
    budget = normalize.TextBudget(remaining=5)
    job = normalize.build_job(
        external_id="1",
        title="T",
        source_url="https://x.com/1",
        description="<p>too long for the budget</p>",
        text_budget=budget,
    )
    assert job is not None and job.description_text is None and budget.skipped == 1


# --- surrogates and timestamps -------------------------------------------------


def test_lone_surrogates_are_removed_but_real_astral_characters_survive():
    hostile = json.loads('"bad\\ud800 title \\udfff!"')
    cleaned = normalize.clean_str(hostile, max_chars=100)
    assert cleaned == "bad title !"
    cleaned.encode("utf-8")  # must not raise
    assert normalize.clean_str("rocket \U0001f680", max_chars=100) == "rocket \U0001f680"


def test_surrogates_are_removed_from_every_normalized_text_field():
    bad = json.loads('"x\\ud83d y"')
    job = normalize.build_job(
        external_id="1",
        title=bad,
        source_url="https://x.com/" + bad.replace(" ", ""),
        locations=[bad],
        department=bad,
        description="<p>" + bad + "</p>",
    )
    assert job is not None
    for text in (job.title, job.source_url, *job.locations, job.department, job.description_text):
        assert text is not None
        text.encode("utf-8")  # every stored string is UTF-8 encodable


@pytest.mark.parametrize(
    "value",
    [
        "0001-01-01T00:00:00+14:00",  # cannot convert to UTC
        "9999-12-31T23:59:59-14:00",  # cannot convert to UTC
        "0001-01-01T00:00:00Z",
        "9999-12-31T23:59:59Z",
        "1989-12-31T23:59:59Z",  # just before the range
        "2101-01-01T00:00:00Z",  # just after the range
        "1990-01-01T00:00:00+05:00",  # 1989-12-31T19:00Z once normalized
        "not a date",
        "",
    ],
)
def test_out_of_range_or_unconvertible_iso_timestamps_are_dropped(value):
    assert normalize.parse_iso_datetime(value) is None


def test_in_range_iso_timestamps_are_normalized_to_utc():
    parsed = normalize.parse_iso_datetime("2026-01-02T10:00:00-05:00")
    assert parsed == datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
    assert parsed.utcoffset() == datetime(2026, 1, 1, tzinfo=UTC).utcoffset()
    assert normalize.parse_iso_datetime("1990-01-01T00:00:00Z") == datetime(1990, 1, 1, tzinfo=UTC)
    assert normalize.parse_iso_datetime("2100-12-31T23:59:59Z") is not None
    assert normalize.parse_iso_datetime("2026-01-02T03:04:05") == datetime(
        2026, 1, 2, 3, 4, 5, tzinfo=UTC
    )


@pytest.mark.parametrize(
    "value",
    [10**15, -(10**13), 0, 631_151_999_999, 4_133_980_800_000, float("nan"), float("inf"), True],
)
def test_out_of_range_or_invalid_epoch_millis_are_dropped(value):
    assert normalize.parse_epoch_millis(value) is None


def test_in_range_epoch_millis_are_accepted():
    assert normalize.parse_epoch_millis(631_152_000_000) == datetime(1990, 1, 1, tzinfo=UTC)
    assert normalize.parse_epoch_millis(1_767_268_800_000) == datetime(2026, 1, 1, 12, tzinfo=UTC)


def test_json_nan_and_infinity_timestamps_cannot_crash_normalization():
    payload = json.loads('{"a": NaN, "b": Infinity, "c": -Infinity}')
    assert [normalize.parse_epoch_millis(v) for v in payload.values()] == [None, None, None]


@pytest.mark.parametrize("value", ["http://[::1", "https://[bad/path", "http://[::1]x"])
def test_safe_url_never_raises_on_malformed_hosts(value):
    assert normalize.safe_url(value) is None
