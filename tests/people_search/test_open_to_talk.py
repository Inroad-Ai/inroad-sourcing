"""open_to_talk: the person's own words, or words naming them, that say they
are happy to be contacted. The sentence comes from the page, never from the
model. Unsure means null, never "no"."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.pipelines.people_search.core.state import Hit
from app.pipelines.people_search.schemas.search import FoundPerson, OpenToTalk
from app.pipelines.people_search.steps.gates import rules as gate_rules
from app.pipelines.people_search.steps.github import rules as github_rules
from app.pipelines.people_search.steps.pages.prompt import NamedPerson, PagePeople
from app.pipelines.people_search.steps.pages.rules import to_person

READ_AT = datetime(2026, 12, 16, tzinfo=UTC)
EVENT = Hit("https://lu.ma/night", "lu.ma", "Night: speakers", "", "event")
OWN = Hit("https://ayeshakhan.example.com/", "ayeshakhan.example.com", "Home", "", "article")


def found(page: str, open_quote: str | None, hit: Hit = EVENT) -> OpenToTalk | None:
    named = NamedPerson(name="Ayesha Khan", title="Head of Product", page=1, open_quote=open_quote)
    person = to_person(
        named,
        hit,
        page,
        seen_at=READ_AT,
        max_quote_chars=300,
        others=["Ayesha Khan", "Bilal Ahmed"],
    )
    assert person is not None
    return person.open_to_talk


def test_the_model_may_leave_the_sentence_out():
    assert (
        PagePeople.model_validate({"people": [{"name": "A B", "page": 1}]}).people[0].open_quote
        is None
    )


def test_a_sentence_that_names_them_is_kept_with_the_page():
    line = "Ayesha Khan is happy to mentor first-time founders."
    assert found(f"Speakers.\n\n{line}", line) == OpenToTalk(quote=line, url=EVENT.url)


def test_the_whole_sentence_of_the_page_is_kept_when_the_model_gives_part_of_it():
    line = "Ayesha Khan is always open to coffee chats about climate."
    kept = found(line, "open to coffee chats")
    assert kept is not None and kept.quote == line


def test_their_own_words_under_their_name_heading_are_kept():
    line = "I'm happy to have a coffee chat with anyone starting out."
    page = f"## Ayesha Khan\n\nHead of Product.\n{line}\n\n## Bilal Ahmed\n\nDesigner."
    kept = found(page, line)
    assert kept is not None and kept.quote == line


def test_their_own_words_on_their_own_site_are_kept():
    line = "Feel free to reach out to me."
    assert found(f"Ayesha Khan, Head of Product.\n\n{line}", line, OWN) is not None


@pytest.mark.parametrize(
    "page,quote",
    [
        # Not on the page.
        ("Ayesha Khan is a product lead.", "Ayesha Khan is happy to mentor founders."),
        # The model cut the "not" off.
        ("Ayesha Khan is not open to coffee chats.", "open to coffee chats"),
        ("Ayesha Khan is no longer happy to mentor.", "happy to mentor"),
        ("Ayesha Khan was happy to talk at last year's event.", "happy to talk"),
        # No phrase that says they are open.
        ("Ayesha Khan loves helping founders grow.", "Ayesha Khan loves helping founders grow."),
        # About somebody else.
        (
            "Ayesha Khan introduced Bilal Ahmed, who is happy to mentor.",
            "who is happy to mentor.",
        ),
        ("Ayesha Khan spoke.\n\n## Bilal Ahmed\n\nI am happy to mentor.", "I am happy to mentor."),
        ("Ayesha Khan spoke.\n\nI am happy to mentor.", "I am happy to mentor."),
        # An address is never passed on.
        (
            "Ayesha Khan is happy to chat at ayesha@example.com.",
            "Ayesha Khan is happy to chat at ayesha@example.com.",
        ),
    ],
)
def test_anything_unsure_is_null(page, quote):
    assert found(page, quote) is None


def test_no_quote_from_the_model_is_null():
    assert found("Ayesha Khan is happy to mentor founders.", None) is None


def _user(bio: str) -> bytes:
    return json.dumps(
        {
            "type": "User",
            "name": "Ada Volt",
            "followers": 50,
            "html_url": "https://github.com/adavolt",
            "bio": bio,
        }
    ).encode()


@pytest.mark.parametrize(
    "bio,quote",
    [
        ("Rust dev. Happy to mentor new contributors.", "Happy to mentor new contributors."),
        ("Not taking mentees. Rust dev.", None),
        ("Rust dev.", None),
    ],
)
def test_a_github_bio_is_checked_by_code(bio, quote):
    repo = github_rules.Repo("volt", "Rust", None, 3, datetime.now(UTC) - timedelta(days=1))
    person, _ = github_rules.to_person(
        _user(bio), repos=[repo], seen_at=READ_AT, max_quote_chars=300
    )
    assert person is not None
    if quote is None:
        assert person.open_to_talk is None
    else:
        assert person.open_to_talk == OpenToTalk(quote=quote, url="https://github.com/adavolt")


def test_merged_repeats_keep_the_open_sentence():
    first = FoundPerson(name="Ayesha Khan")
    second = FoundPerson(name="Ayesha Khan", open_to_talk=OpenToTalk(quote="q", url="u"))
    gate_rules.merge(first, second)
    assert first.open_to_talk == second.open_to_talk


def test_an_abbreviation_ending_a_sentence_does_not_glue_it_to_the_next():
    line = "Ayesha Khan is happy to mentor."
    kept = found(f"Ayesha Khan worked at IBM. {line}", line)
    assert kept is not None and kept.quote == line
