"""Canonical normalization and key formats (DESIGN.md 5.2). The golden
vectors pin the formats: a change here silently orphans stored rows and
suppressions, so it must be a deliberate, migrated change."""

from __future__ import annotations

import hashlib
import random
import struct

import pytest

from app.domain.people import ProfileHost
from app.domain.people_keys import (
    CanonicalEncodingError,
    email_value_key,
    encode_fields,
    length_prefixed,
    name_key,
    name_key_form,
    normalize_name,
    normalize_title,
    profile_value_key,
    revision_hash,
    title_key,
)


def _lp(value: str) -> bytes:
    data = value.encode()
    return struct.pack(">I", len(data)) + data


# --- golden vectors ------------------------------------------------------------


def test_name_key_golden_vector():
    assert name_key("Jane Doe") == (
        "1ea317baa07879aa4a1039b5b8be94b4577e8a718dd6f51a0fb7834528a519f0"
    )
    # Independently derived from the documented format.
    expected = hashlib.sha256(_lp("name:v1") + _lp("jane doe")).hexdigest()
    assert name_key("Jane Doe") == expected


def test_title_key_golden_vector():
    assert title_key("Co-founder & CEO") == (
        "d935c05bf64b17a8ca75c45cd52577800b2bd00ea165f7580eee45ce7d4b8020"
    )
    expected = hashlib.sha256(_lp("title:v1") + _lp("co, founder and ceo")).hexdigest()
    assert title_key("Co-founder & CEO") == expected


def test_revision_hash_golden_vector_and_order_independence():
    golden = "d6c0da56410d549a5c83a89238778f523974bc885936c1cdcdf6f1e96f176dda"
    assert revision_hash([("a", "b"), ("c",)]) == golden
    assert revision_hash([("c",), ("a", "b")]) == golden


def test_keys_are_full_length_sha256():
    assert len(name_key("Jane Doe")) == 64
    assert len(title_key("CEO")) == 64


# --- canonical encoding --------------------------------------------------------


def test_length_prefix_makes_field_boundaries_unambiguous():
    assert encode_fields(("ab", "c")) != encode_fields(("a", "bc"))
    assert encode_fields(("a:b",)) != encode_fields(("a", "b"))
    assert length_prefixed("é") == struct.pack(">I", 2) + "é".encode()


@pytest.mark.parametrize(
    "value",
    ["", "jane​doe", "jane\x00doe", "jane\ndoe", "é", "a‮b"],
)
def test_non_canonical_fields_are_refused_not_repaired(value):
    with pytest.raises(CanonicalEncodingError):
        length_prefixed(value)


def test_empty_name_or_title_has_no_key():
    with pytest.raises(CanonicalEncodingError):
        name_key("Dr. (she/her)")
    with pytest.raises(CanonicalEncodingError):
        title_key("  ,  ")


# --- names ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "display"),
    [
        ("Dr. Jane  Doe, PhD", "Jane Doe"),
        ("Mrs Jane Doe Jr.", "Jane Doe"),
        ("Prof. Ada Lovelace III", "Ada Lovelace"),
        ("Jane Doe (she/her)", "Jane Doe"),
        ("Mary Smith (née Jones)", "Mary Smith"),
        ("Jane [Engineering] Doe", "Jane Doe"),
        ("Jane Doe, M.D.", "Jane Doe"),
        ("José Núñez", "José Núñez"),
        ("Ｊａｎｅ Doe", "Jane Doe"),  # full-width (NFKC)
    ],
)
def test_normalize_name_removes_decoration_and_keeps_spelling(raw, display):
    assert normalize_name(raw) == display


def test_former_names_and_pronouns_are_never_kept():
    assert "Jones" not in normalize_name("Mary Smith (née Jones)")
    assert "she" not in normalize_name("Jane Doe (she/her)")
    assert normalize_name("Jane Doe ((nested) aside)") == "Jane Doe"


def test_key_form_folds_case_and_diacritics_only():
    assert name_key_form("José Núñez") == name_key_form("JOSE NUNEZ") == "jose nunez"
    assert name_key("José Núñez") == name_key("jose nunez")


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Jon Smith", "Jonathan Smith"),
        ("J. Smith", "John Smith"),
        ("Smith Jane", "Jane Smith"),
        ("Jane Doe", "Jane Doe-Smith"),
    ],
)
def test_variants_are_never_the_same_key(a, b):
    assert name_key(a) != name_key(b)


def test_invisible_characters_cannot_split_one_name_into_two_keys():
    plain = name_key("Jane Doe")
    for sneaky in ("Ja​ne Doe", "Jane Doe", "Jane Doe", "‎Jane Doe‏"):
        assert name_key(sneaky) == plain


def test_name_normalization_is_idempotent_under_random_decoration():
    rng = random.Random(8)
    decorations = ["Dr. ", "Mr ", "Prof ", "", " PhD", " Jr.", " (x)", " [y]", "  "]
    for _ in range(500):
        base = rng.choice(["Jane Doe", "Ana María López", "Li Wei", "Ola Nordmann"])
        raw = rng.choice(decorations[:4]) + base + rng.choice(decorations[4:])
        once = normalize_name(raw)
        assert normalize_name(once) == once
        assert name_key_form(once) == name_key_form(raw)


# --- titles --------------------------------------------------------------------


def test_title_separators_are_equivalent():
    assert normalize_title("VP, Sales") == normalize_title("VP - Sales") == "vp, sales"
    assert title_key("Co-Founder & CEO") == title_key("co-founder and ceo")
    assert title_key("Head of Sales") != title_key("Head of Marketing")


# --- emails --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "key"),
    [
        ("Jane.Doe@Acme.com", "jane.doe@acme.com"),
        (" jane@acme.com ", "jane@acme.com"),
        ("jane+team@mail.acme.co.uk", "jane+team@mail.acme.co.uk"),
        ("jane@bücher.de", "jane@xn--bcher-kva.de"),
    ],
)
def test_email_value_key(raw, key):
    assert email_value_key(raw) == key


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "jane",
        "jane@",
        "@acme.com",
        "jane@@acme.com",
        "jane@acme",
        "jane doe@acme.com",
        ".jane@acme.com",
        "jane.@acme.com",
        "ja..ne@acme.com",
        "jane@acme..com",
        "jane@-acme.com",
        "jane@1.2.3.4",
        "jane(at)acme.com",
        "jane[at]acme[dot]com",
        "a" * 65 + "@acme.com",
        "jane@" + "a" * 250 + ".com",
    ],
)
def test_malformed_emails_are_refused_never_repaired(raw):
    assert email_value_key(raw) is None


# --- profile links -------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "host", "key"),
    [
        (
            "https://www.linkedin.com/in/Jane-Doe/?trk=x",
            ProfileHost.LINKEDIN,
            "https://linkedin.com/in/jane-doe",
        ),
        ("http://github.com/janedoe", ProfileHost.GITHUB, "https://github.com/janedoe"),
        ("https://x.com/JaneDoe#top", ProfileHost.X, "https://x.com/janedoe"),
        ("https://twitter.com/jane_doe/", ProfileHost.TWITTER, "https://twitter.com/jane_doe"),
    ],
)
def test_profile_value_key(raw, host, key):
    assert profile_value_key(raw) == (host, key)


@pytest.mark.parametrize(
    "raw",
    [
        "https://www.linkedin.com/company/acme",
        "https://www.linkedin.com/posts/jane-doe_123",
        "https://www.linkedin.com/jobs/view/1",
        "https://uk.linkedin.com/in/jane-doe",
        "https://linkedin.com.evil.com/in/jane-doe",
        "https://jane@linkedin.com/in/jane-doe",
        "https://linkedin.com:8443/in/jane-doe",
        "ftp://linkedin.com/in/jane-doe",
        "javascript:alert(1)",
        "https://github.com/orgs",
        "https://github.com/acme/repo",
        "https://x.com/search",
        "https://x.com/i/web/status/1",
        "https://facebook.com/jane",
        "https://linkedin.com\\@evil.com/in/x",
        "linkedin.com/in/jane-doe",
    ],
)
def test_non_profile_links_are_refused(raw):
    assert profile_value_key(raw) is None
