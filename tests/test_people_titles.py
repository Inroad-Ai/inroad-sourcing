"""The deterministic title lexicon (DESIGN.md 5.1, D2): labels of the
words on the page, never a judgment, `unknown` rather than a guess."""

from __future__ import annotations

import pytest

from app.domain.people import RoleFunction as F
from app.domain.people import RoleSeniority as S
from app.domain.people_titles import TITLE_LEXICON_VERSION, has_lexicon_term, label_title


@pytest.mark.parametrize(
    ("title", "function", "seniority"),
    [
        ("CEO", F.EXECUTIVE, S.C_LEVEL),
        ("Founder", F.EXECUTIVE, S.FOUNDER),
        ("Co-founder & CEO", F.EXECUTIVE, S.FOUNDER),
        ("Co-founder & CTO", F.ENGINEERING, S.FOUNDER),
        ("Chief Technology Officer", F.ENGINEERING, S.C_LEVEL),
        ("SVP & Chief Revenue Officer", F.SALES, S.C_LEVEL),
        ("Vice President, Sales", F.SALES, S.VP),
        ("President", F.EXECUTIVE, S.C_LEVEL),
        ("VP Sales & Marketing", F.OTHER, S.VP),
        ("Head of People", F.PEOPLE, S.HEAD_OR_DIRECTOR),
        ("Director of Product", F.PRODUCT, S.HEAD_OR_DIRECTOR),
        ("Engineering Manager", F.ENGINEERING, S.MANAGER),
        ("Senior Software Engineer", F.ENGINEERING, S.INDIVIDUAL),
        ("Technical Recruiter", F.OTHER, S.INDIVIDUAL),
        ("Talent Acquisition Partner", F.RECRUITING, S.UNKNOWN),
        ("General Counsel", F.LEGAL, S.UNKNOWN),
        ("CFO", F.FINANCE, S.C_LEVEL),
        ("COO", F.OPERATIONS, S.C_LEVEL),
        ("Chairman of the Board", F.EXECUTIVE, S.C_LEVEL),
        ("Board Member", F.UNKNOWN, S.UNKNOWN),
        ("Chief Happiness Officer", F.UNKNOWN, S.C_LEVEL),
        ("Wizard", F.UNKNOWN, S.UNKNOWN),
    ],
)
def test_lexicon_labels(title, function, seniority):
    labels = label_title(title)
    assert (labels.function, labels.seniority) == (function, seniority)
    assert labels.lexicon_version == TITLE_LEXICON_VERSION


@pytest.mark.parametrize(
    ("title", "not_seniority"),
    [
        ("Vice President of Engineering", S.C_LEVEL),  # never read as "president"
        ("Managerial Accountant", S.MANAGER),  # whole words only
        ("Headless CMS Lead", S.HEAD_OR_DIRECTOR),
    ],
)
def test_partial_words_and_vice_president_do_not_mislabel(title, not_seniority):
    assert label_title(title).seniority is not not_seniority


def test_sales_alone_is_a_function_without_seniority():
    labels = label_title("Sales")
    assert labels.function is F.SALES
    assert labels.seniority is S.UNKNOWN


def test_advisor_is_never_a_title_label():
    # Advisor affiliation comes only from an explicit section (D10); the
    # lexicon has no advisor concept at all.
    labels = label_title("Financial Advisor")
    assert labels.function is F.FINANCE
    assert labels.seniority is S.UNKNOWN
    assert "advisor" not in {member.value for member in F} | {member.value for member in S}


def test_has_lexicon_term():
    assert has_lexicon_term("Head Chef")
    assert not has_lexicon_term("Jane Doe")
    assert not has_lexicon_term("Wizard")
