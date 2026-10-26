"""Hacker News "Who is hiring?" parsing (app/signals/hn.py). Every item here
is synthetic, written in the official API's shape: no real post, author or
contact detail is copied into the suite."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

import pytest

from app.domain.job_board import JobProvider
from app.domain.signals import MAX_EXCERPT_CHARS
from app.signals.hn import (
    HIRING_THREAD_AUTHOR,
    MAX_ITEM_BYTES,
    MAX_LINKS_PER_POST,
    HnItem,
    HnParseError,
    PostParseStatus,
    hiring_thread_month,
    item_url,
    mention_of,
    parse_item,
    parse_post,
    parse_submissions,
    user_url,
)

THREAD_ID = 1000
POSTED = 1790000000


def body(**fields: Any) -> bytes:
    return json.dumps(fields).encode()


def item(**fields: Any) -> HnItem:
    parsed = parse_item(body(**fields))
    assert parsed is not None
    return parsed


def thread(title: str = "Ask HN: Who is hiring? (October 2026)", **fields: Any) -> HnItem:
    defaults = {"id": THREAD_ID, "type": "story", "by": HIRING_THREAD_AUTHOR, "title": title}
    return item(**{**defaults, **fields})


def post(text: str, **fields: Any) -> HnItem:
    defaults = {"id": 2000, "type": "comment", "parent": THREAD_ID, "time": POSTED, "text": text}
    return item(**{**defaults, **fields})


def parsed(text: str, **fields: Any):
    result = parse_post(post(text, **fields), thread_id=THREAD_ID)
    assert result is not None
    return result


# --- items ----------------------------------------------------------------------------


def test_an_item_keeps_the_fields_the_parser_needs():
    parsed_item = item(
        id=7,
        type="comment",
        by="someone",
        time=POSTED,
        text="hi",
        parent=3,
        kids=[8, 9],
    )
    assert parsed_item == HnItem(
        id=7,
        type="comment",
        by="someone",
        time=datetime.fromtimestamp(POSTED, tz=UTC),
        title=None,
        text="hi",
        parent=3,
        kids=(8, 9),
        deleted=False,
        dead=False,
    )
    assert parsed_item.is_live


def test_null_is_an_unknown_item_not_an_error():
    assert parse_item(b"null") is None


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"<html>rate limited</html>",
        b"[1, 2]",
        b'"text"',
        body(type="story"),
        body(id=0),
        body(id=-1),
        body(id=True),
        body(id="12"),
        body(id=1, kids="2,3"),
        body(id=1, kids=[2, "3"]),
        body(id=1, kids=[2, False]),
    ],
)
def test_a_malformed_item_is_an_error_never_an_empty_one(raw):
    with pytest.raises(HnParseError):
        parse_item(raw)


def test_an_oversized_item_is_refused_before_parsing():
    with pytest.raises(HnParseError):
        parse_item(b" " * (MAX_ITEM_BYTES + 1))


def test_optional_fields_of_the_wrong_type_read_as_missing():
    parsed_item = item(id=1, type=5, by=[], time="yesterday", title="  ", text=None, parent="3")
    assert (parsed_item.type, parsed_item.by, parsed_item.time) == (None, None, None)
    assert (parsed_item.title, parsed_item.text, parsed_item.parent) == (None, None, None)


@pytest.mark.parametrize(("flag", "value"), [("deleted", True), ("dead", True)])
def test_deleted_and_dead_items_are_not_live(flag, value):
    assert not item(id=1, **{flag: value}).is_live


def test_only_a_literal_true_marks_an_item_deleted():
    assert item(id=1, deleted="true", dead=1).is_live


# --- threads --------------------------------------------------------------------------


def test_the_monthly_hiring_thread_gives_its_month():
    assert hiring_thread_month(thread()) == date(2026, 10, 1)


@pytest.mark.parametrize(
    "candidate",
    [
        thread("Ask HN: Who wants to be hired? (October 2026)"),
        thread("Ask HN: Freelancer? Seeking freelancer? (October 2026)"),
        thread("Ask HN: Who is hiring? (Octember 2026)"),
        thread("ask hn: who is hiring? (october 2026)"),
        thread("Ask HN: Who is hiring? (October 2026) [updated]"),
        thread(by="someone_else"),
        thread(type="comment"),
        thread(dead=True),
        thread(deleted=True),
    ],
)
def test_anything_but_a_live_whoishiring_hiring_thread_is_refused(candidate):
    assert hiring_thread_month(candidate) is None


# --- posts ----------------------------------------------------------------------------


def test_a_pipe_header_gives_the_company_its_fields_and_its_links():
    result = parsed(
        "Acme Robotics | Senior Backend Engineer | Remote (EU) | Full-time | "
        '<a href="https:&#x2F;&#x2F;acme.test&#x2F;" rel="nofollow">'
        "https:&#x2F;&#x2F;acme.test&#x2F;</a>"
        "<p>We build robot arms. Apply at "
        '<a href="https:&#x2F;&#x2F;jobs.lever.co&#x2F;acme-robotics&#x2F;123">'
        "https:&#x2F;&#x2F;jobs.lever.co&#x2F;acme-robotics&#x2F;123</a>"
    )
    assert result.status is PostParseStatus.PARSED
    assert result.item_id == 2000 and result.thread_id == THREAD_ID
    assert result.posted_at == datetime.fromtimestamp(POSTED, tz=UTC)
    assert result.company_name == "Acme Robotics"
    assert result.header_fields == (
        "Senior Backend Engineer",
        "Remote (EU)",
        "Full-time",
        "https://acme.test/",
    )
    assert result.header.startswith("Acme Robotics | Senior Backend Engineer")
    site, board = result.links
    assert (site.url, site.host, site.board) == ("https://acme.test/", "acme.test", None)
    assert board.host == "jobs.lever.co"
    assert board.board is not None
    assert (board.board.provider, board.board.token) == (JobProvider.LEVER, "acme-robotics")


@pytest.mark.parametrize(
    ("first_field", "company"),
    [
        ("Acme (YC W24)", "Acme"),
        ("Acme (Series B) (Remote-first)", "Acme"),
        ('Acme (<a href="https://acme.test">https://acme.test</a>)', "Acme"),
        ('Acme <a href="https://acme.test">https://acme.test</a>', "Acme"),
        ("*Acme", "Acme"),
        ("Acme Labs / Globex", "Acme Labs / Globex"),
        ("acme.test", "acme.test"),
    ],
)
def test_the_company_is_the_first_field_without_urls_or_trailing_notes(first_field, company):
    assert parsed(f"{first_field} | Engineer | Remote").company_name == company


def test_header_decoration_is_trimmed_from_every_field():
    result = parsed("*Acme | Engineers (Senior, Staff) | US ONSITE PREFERRED | Full-time*")
    assert result.company_name == "Acme"
    assert result.header_fields[-1] == "Full-time"


@pytest.mark.parametrize(
    "header",
    [
        "Acme (Remote US) — Full-Stack Engineer — TypeScript",
        "Acme (Remote US) – Full-Stack Engineer – TypeScript",
    ],
)
def test_spaced_long_dashes_separate_fields_when_there_is_no_pipe(header):
    dashed = parsed(header)
    assert dashed.company_name == "Acme"
    assert dashed.header_fields == ("Full-Stack Engineer", "TypeScript")


def test_a_plain_hyphen_never_separates_fields():
    assert parsed("Please normalize 4DWW - Four Day Work Week").status is (
        PostParseStatus.NO_HEADER
    )
    piped = parsed("Acme | Hybrid - Onsite (London) | $150-210K")
    assert piped.header_fields == ("Hybrid - Onsite (London)", "$150-210K")


def test_only_the_first_line_is_the_header():
    result = parsed("Acme | Engineer | NYC\nWe build things | and more things<p>Details")
    assert result.header == "Acme | Engineer | NYC"
    assert result.header_fields == ("Engineer", "NYC")


@pytest.mark.parametrize(
    "text",
    [
        "Rust developer at Acme in Amsterdam<p>Apply by email.",
        "Acme builds robots. We are hiring.",
        "Acme | ",
        "| Engineer",
    ],
)
def test_a_post_without_a_header_has_no_company(text):
    result = parsed(text)
    assert result.status is PostParseStatus.NO_HEADER
    assert result.company_name is None and result.header_fields == ()


@pytest.mark.parametrize(
    "first_field",
    [
        "We are a small team building tools for hospitals across the region",
        "https://acme.test",
        "(Series B)",
        "$150k",
        "x" * 81,
        "Lead SWE",
        "Senior Python Backend Engineer",
        "Remote (US) Close",
        "ONSITE",
        "Cologne, Germany",
        "We’re hiring at Acme",
        "SaaS Startup",
    ],
)
def test_a_first_field_that_is_not_a_name_is_reported_not_guessed(first_field):
    result = parsed(f"{first_field} | Engineer | Remote")
    assert result.status is PostParseStatus.NO_COMPANY
    assert result.company_name is None
    assert result.header_fields == ("Engineer", "Remote")


def test_links_skip_hn_itself_other_schemes_and_duplicates():
    result = parsed(
        "Acme | Engineer<p>"
        '<a href="https://news.ycombinator.com/item?id=1">earlier thread</a> '
        '<a href="item?id=2">relative HN link</a> '
        '<a href="mailto:jobs@acme.test">email</a> '
        '<a href="javascript:alert(1)">x</a> '
        '<a href="http://[::1">broken</a> '
        '<a href="https://acme.test/careers?utm_source=hn">careers</a> '
        '<a href="https://ACME.test/careers">careers again</a>'
    )
    assert [link.url for link in result.links] == ["https://acme.test/careers"]


def test_links_per_post_are_capped():
    anchors = "".join(
        f'<a href="https://site{n}.test/">site {n}</a> ' for n in range(MAX_LINKS_PER_POST + 5)
    )
    assert len(parsed(f"Acme | Engineer<p>{anchors}").links) == MAX_LINKS_PER_POST


def test_the_header_is_bounded_to_an_excerpt():
    result = parsed("Acme | " + "Engineer, " * 100)
    assert len(result.header) <= MAX_EXCERPT_CHARS


@pytest.mark.parametrize(
    "candidate",
    [
        post("Acme | Engineer", parent=999),  # a reply, or another thread's post
        post("Acme | Engineer", deleted=True),
        post("Acme | Engineer", dead=True),
        post("Acme | Engineer", type="story"),
        post("   "),
    ],
)
def test_only_live_top_level_comments_of_the_thread_are_posts(candidate):
    assert parse_post(candidate, thread_id=THREAD_ID) is None


def test_a_post_does_not_carry_its_author():
    result = parsed("Acme | Engineer", by="someone")
    assert "someone" not in repr(result)


# --- users and urls -------------------------------------------------------------------


def test_submissions_are_the_users_item_ids_in_api_order():
    raw = body(id=HIRING_THREAD_AUTHOR, submitted=[30, 20, 10], karma=5)
    assert parse_submissions(raw, username=HIRING_THREAD_AUTHOR) == (30, 20, 10)
    assert parse_submissions(body(id=HIRING_THREAD_AUTHOR), username=HIRING_THREAD_AUTHOR) == ()


@pytest.mark.parametrize(
    "raw",
    [
        b"null",
        b"[]",
        body(id="someone_else", submitted=[1]),
        body(id=HIRING_THREAD_AUTHOR, submitted="1,2"),
        body(id=HIRING_THREAD_AUTHOR, submitted=[1, -2]),
    ],
)
def test_a_wrong_or_malformed_user_is_an_error(raw):
    with pytest.raises(HnParseError):
        parse_submissions(raw, username=HIRING_THREAD_AUTHOR)


def test_api_urls_are_built_from_ids_on_the_api_host():
    assert item_url(42) == "https://hacker-news.firebaseio.com/v0/item/42.json"
    assert user_url(HIRING_THREAD_AUTHOR) == (
        "https://hacker-news.firebaseio.com/v0/user/whoishiring.json"
    )


# --- mentions -------------------------------------------------------------------------


def test_a_parsed_post_mentions_its_company_with_every_link():
    result = parsed(
        'Acme | Engineer<p><a href="https://acme.com/">site</a> '
        '<a href="https://jobs.lever.co/acme-robotics/1">apply</a>'
    )
    mention = mention_of(result)
    assert mention is not None
    assert mention.name == "Acme"
    assert [(link.url, link.board_provider, link.board_token) for link in mention.links] == [
        ("https://acme.com/", None, None),
        ("https://jobs.lever.co/acme-robotics/1", "lever", "acme-robotics"),
    ]


@pytest.mark.parametrize("text", ["Rust developer at Acme", "Lead SWE | Toronto"])
def test_a_post_without_a_company_mentions_nothing(text):
    assert mention_of(parsed(text)) is None
