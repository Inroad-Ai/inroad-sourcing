"""A title that names another employer is not somebody who works here."""

import pytest

from app.pipelines.founder_customers.steps.research.employers import works_elsewhere

ACME = ["Acme Cloud", "acme"]


@pytest.mark.parametrize(
    "title",
    [
        "CTO, Globex",
        "CTO at Globex",
        "Head of Platform @ Globex",
        "Partner at Initech Capital",
        "Chief Technology Officer, Globex",
        "Professor of Nursing, Springfield University",
        "Former CTO at Globex",
    ],
)
def test_another_employer_in_the_title(title):
    assert works_elsewhere(title, ACME)


@pytest.mark.parametrize(
    "title",
    [
        "CTO",
        "CTO at Acme",
        "CTO, Acme Cloud Inc.",
        "VP, Engineering",
        "Software Engineer, Payments",
        "Director, Information Technology",
        "CEO, Co-founder",
        "President, North America",
        "CEO, previously at Globex",
        "Founder & CEO (ex-Globex)",
        "Engineer working at scale",
        "",
    ],
)
def test_a_job_here_stays(title):
    assert not works_elsewhere(title, ACME)


def test_a_website_named_by_its_initials_is_the_same_company():
    assert not works_elsewhere("Partner at Northern Consulting House", ["nch"])
