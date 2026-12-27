"""Team pages of clinics, firms and schools: the layouts and job titles that
gave nobody, so a founder had no one to write to."""

from __future__ import annotations

import pytest

from app.domain.people_acceptance import accept_title
from app.people.extract import extract_people
from app.people.pages import PeoplePageKind, classify_people_page


def people(body: str, *, body_class: str = "") -> dict[str, str | None]:
    html = f'<html><body class="{body_class}">{body}</body></html>'
    found = extract_people(html, page_url="https://clinic.test/team", company_domain="clinic.test")
    return {c.display_name: c.title for c in found.candidates}


LINES = """
<h2>Meet the team</h2>
<div><h3>Dr Sana Kader</h3></div><p>Principal Dentist / Owner</p><p>Sana likes walking.</p>
<section><h3>Zoe Boden</h3></section><p>Dental Nurse</p>
<h3>Teeth Whitening</h3><p>From £200.</p>
"""


def test_names_each_followed_by_a_title_are_read_without_cards():
    assert people(LINES) == {"Sana Kader": "Principal Dentist / Owner", "Zoe Boden": "Dental Nurse"}


@pytest.mark.parametrize(
    "wrap",
    [
        lambda html: people(html, body_class="page wp-custom-logo"),
        lambda html: people(f'<article class="post-26 page type-page">{html}</article>'),
        lambda html: people(f'<div class="preview prevent-scroll">{html}</div>'),
    ],
)
def test_wordpress_page_classes_do_not_hide_the_page(wrap):
    assert len(wrap(LINES)) == 2


def test_a_blog_post_and_testimonials_are_still_left_out():
    assert people(f'<article class="post-26 post type-post">{LINES}</article>') == {}
    assert people(f'<div class="testimonials">{LINES}</div>') == {}


def test_a_comment_in_the_source_is_not_a_second_name():
    card = "<div class='c'><!-- Hero Container --><h3>{}</h3><p>{}</p></div>"
    html = card.format("Anna Jones", "Payroll Manager") + card.format("Lee Murphy", "Director")
    assert people(html) == {"Anna Jones": "Payroll Manager", "Lee Murphy": "Director"}


def test_one_name_with_a_title_is_not_a_team():
    assert people("<h3>Anna Jones</h3><p>Practice Manager</p>") == {}


@pytest.mark.parametrize(
    ("first", "second"),
    [
        # A menu.
        (
            ("Repackaging Optimization", "Provider Data Management"),
            ("Industry Insights", "AI Ethics"),
        ),
        # Sentences.
        (("Each of our partners is", "a qualified accountant"), ("FCCA stands for", "Fellow")),
        (("Potters Bar", ", and we are an accountant"), ("New Barnet", ", and an accountant")),
    ],
)
def test_menus_and_sentences_are_not_people(first, second):
    lines = "".join(f"<h3>{name}</h3><p>{title}</p>" for name, title in (first, second))
    cards = "".join(
        f"<div class='c'><h3>{name}</h3><p>{title}</p></div>" for name, title in (first, second)
    )
    assert people(lines) == {} and people(cards) == {}


def test_a_sentence_about_someone_is_not_their_title():
    card = "<div class='c'><h3>{}</h3><p>{}</p></div>"
    html = (
        card.format("Louise Pennington", "Louise is a forensic accountant")
        + card.format("Anna Jones", "Payroll Manager")
        + card.format("Lee Murphy", "Director")
    )
    assert people(html)["Louise Pennington"] is None


def test_names_with_small_words_are_names():
    html = "<h3>Chesley van der Veen</h3><p>Manager</p><h3>Ana de la Cruz</h3><p>Director</p>"
    assert set(people(html)) == {"Chesley van der Veen", "Ana de la Cruz"}


@pytest.mark.parametrize(
    "path",
    ["dental-team.html", "meet-our-team", "about-us/our-dentists", "our-staff.php"],
)
def test_other_names_for_a_team_page(path):
    assert classify_people_page(f"https://clinic.test/{path}") is PeoplePageKind.TEAM


def test_a_title_does_not_start_with_punctuation():
    assert accept_title(", and we act for over 3,000 clients").title is None
    assert accept_title("(Interim) Head of School").title is not None
