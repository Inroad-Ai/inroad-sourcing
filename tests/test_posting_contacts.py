import pytest

from app.discovery.posting_contacts import MAX_CONTACTS, ContactRelation, posting_contacts


def _found(text: str) -> list[tuple[str, str | None, str | None, str | None]]:
    return [
        (c.relation.value, c.name, c.title, c.email)
        for c in posting_contacts(text, domain="acme.com")
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "You will report to our VP of Engineering and work with the platform team.",
            [("reports_to", None, "VP of Engineering", None)],
        ),
        (
            "Reporting to Sara Ahmed, our Head of Data, you will build pipelines.",
            [("reports_to", "Sara Ahmed", "Head of Data", None)],
        ),
        (
            "This role reports directly to the CTO (Ali Khan).",
            [("reports_to", "Ali Khan", "CTO", None)],
        ),
        (
            "You'll be managed by the Engineering Manager, Platform.",
            [("reports_to", None, "Engineering Manager", None)],
        ),
        (
            "You will report to an RN Lead throughout the length of your contract.",
            [("reports_to", None, "RN Lead", None)],
        ),
    ],
)
def test_reads_who_the_role_reports_to(text, expected):
    assert _found(text) == expected


def test_a_hiring_contact_keeps_the_email_given_later_for_the_same_person():
    text = "Hiring manager: Jane Doe. Questions? Reach out to Jane Doe at jane@acme.com."

    assert _found(text) == [("hiring_contact", "Jane Doe", "Hiring manager", "jane@acme.com")]


def test_an_email_off_the_company_domain_is_dropped():
    assert _found("Questions? Email Tom Hardy (tom@gmail.com).") == [
        ("hiring_contact", "Tom Hardy", None, None)
    ]


def test_a_subdomain_email_counts_as_the_company_own():
    found = posting_contacts("Reach out to Jane Doe at jane@eu.acme.com.", domain="acme.com")

    assert found[0].email == "jane@eu.acme.com"


@pytest.mark.parametrize(
    "text",
    [
        "Please report to the office twice a week.",
        "Contact the recruiter for details. Reach out to us at jobs@acme.com.",
        "This position reports to Pharmacy Operations and collaborates widely.",
        "",
        None,
    ],
)
def test_names_nobody_when_the_posting_does_not(text):
    assert posting_contacts(text, domain="acme.com") == []


def test_a_team_after_a_title_is_not_a_name():
    found = _found("You will report to the Global Head of Sales, Payward Services, as an IC.")

    assert found == [("reports_to", None, "Global Head of Sales", None)]


def test_the_excerpt_is_the_sentence_that_names_them():
    found = posting_contacts(
        "We build payments. You will report to our Head of Platform. Apply now.",
        domain="acme.com",
    )

    assert found[0].relation is ContactRelation.REPORTS_TO
    assert found[0].excerpt == "You will report to our Head of Platform."


def test_returns_at_most_a_few_contacts():
    text = " ".join(f"You will report to the Head of Team{n}." for n in range(10))

    assert len(posting_contacts(text, domain="acme.com")) == MAX_CONTACTS
