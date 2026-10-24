"""Conservative identity resolution (DESIGN.md section 7). False negatives
over wrong merges: ambiguity rejects the whole name for the run, and an
ambiguous identity never acquires a contact channel."""

from __future__ import annotations

import random
from datetime import timedelta

from app.domain.people import (
    AffiliationKind,
    ChannelKind,
    ChannelOrigin,
    RoleFunction,
)
from app.domain.people_identity import (
    ChannelCandidate,
    ExistingRole,
    ExistingState,
    IdentityRejection,
    PersonCandidate,
    check_against_existing,
    resolve_people,
)
from app.domain.people_keys import name_key
from tests.people_helpers import NOW, evidence

STAFF = AffiliationKind.STAFF
BOARD = AffiliationKind.BOARD
WINDOW = timedelta(days=90)


def email(value: str, page: str = "https://acme.com/team", revision: str = "r1"):
    return ChannelCandidate(
        kind=ChannelKind.EMAIL,
        value=value,
        value_key=value.lower(),
        origin=ChannelOrigin.PAGE_MAILTO,
        evidence=evidence(page=page, revision=revision, excerpt=f"contact {value}"),
    )


def card(
    name: str,
    title: str | None = None,
    *,
    kind: AffiliationKind = STAFF,
    page: str = "https://acme.com/team",
    revision: str = "r1",
    channels: tuple[ChannelCandidate, ...] = (),
    excerpt: str | None = None,
) -> PersonCandidate:
    return PersonCandidate(
        display_name=name,
        kind=kind,
        title=title,
        evidence=evidence(page=page, revision=revision, excerpt=excerpt or f"{name} {title or ''}"),
        channels=channels,
    )


def resolve(*cards: PersonCandidate):
    return resolve_people(list(cards), domain="acme.com")


# --- basic resolution ----------------------------------------------------------


def test_one_person_with_role_and_channel():
    result = resolve(card("Jane Doe", "VP Engineering", channels=(email("jane@acme.com"),)))
    (person,) = result.people
    assert person.name_key == name_key("Jane Doe")
    assert person.domain == "acme.com"
    (affiliation,) = person.affiliations
    assert affiliation.kind is STAFF
    (role,) = affiliation.roles
    assert role.function is RoleFunction.ENGINEERING
    assert [channel.value_key for channel in person.channels] == ["jane@acme.com"]
    assert result.rejected == ()


def test_same_name_same_title_merges_and_case_variants_share_identity():
    result = resolve(
        card("Jane Doe", "CEO"),
        card("JANE DOE", "CEO", page="https://acme.com/about"),
        card("Jane Doe", "Co-founder & CEO", page="https://acme.com/leadership"),
    )
    (person,) = result.people
    assert person.display_name == "Jane Doe"  # mixed case preferred, deterministic
    assert len(person.affiliations[0].roles) == 2  # two titles, same function: two role rows


# --- rule 2: same page, same kind, different titles ---------------------------------


def test_same_name_two_titles_on_one_page_is_rejected_entirely():
    result = resolve(
        card("John Smith", "Account Executive", channels=(email("jsmith@acme.com"),)),
        card("John Smith", "Senior Engineer"),
        card("Jane Doe", "CEO"),
    )
    assert [person.name_key for person in result.people] == [name_key("Jane Doe")]
    assert result.rejected[0].reason is IdentityRejection.SAME_PAGE_TITLE_CONFLICT
    assert result.counters.names_rejected == 1


def test_rejection_keeps_no_name_title_or_channel_value():
    result = resolve(
        card("John Smith", "Sales Lead", channels=(email("jsmith@acme.com"),)),
        card("John Smith", "Designer"),
    )
    (rejected,) = result.rejected
    assert set(vars(rejected)) == {"name_key", "reason"}
    assert "John" not in repr(result) and "jsmith" not in repr(result)


# --- rule 3: different pages, conflicting functions --------------------------------


def test_conflicting_functions_across_pages_reject_the_name():
    result = resolve(
        card("John Smith", "Software Engineer"),
        card("John Smith", "Sales Director", page="https://acme.com/about"),
    )
    assert result.people == ()
    assert result.rejected[0].reason is IdentityRejection.CROSS_PAGE_FUNCTION_CONFLICT


def test_unknown_function_never_conflicts():
    result = resolve(
        card("Jane Doe", "Software Engineer"),
        card("Jane Doe", "Wizard", page="https://acme.com/about"),
        card("Jane Doe", None, page="https://acme.com/people"),
    )
    assert len(result.people) == 1


def test_multi_function_title_conflicts_with_a_single_function():
    result = resolve(
        card("Jane Doe", "VP Sales & Marketing"),
        card("Jane Doe", "VP Sales", page="https://acme.com/about"),
    )
    assert result.people == ()


# --- rule 5: multiple roles ---------------------------------------------------------


def test_staff_and_board_on_one_page_are_two_affiliations_not_a_conflict():
    result = resolve(card("Jane Doe", "CEO"), card("Jane Doe", "Chair", kind=BOARD))
    (person,) = result.people
    assert {affiliation.kind for affiliation in person.affiliations} == {STAFF, BOARD}


def test_staff_and_board_titles_are_compared_within_their_own_kind_only():
    result = resolve(
        card("Jane Doe", "Software Engineer"),
        card("Jane Doe", "Board Member", kind=BOARD, page="https://acme.com/board"),
        card("Jane Doe", "Chairman", kind=BOARD, page="https://acme.com/about"),
    )
    assert len(result.people) == 1


def test_explicit_advisor_kind_is_kept_as_given():
    result = resolve(card("Ola Nordmann", "Advisor", kind=AffiliationKind.ADVISOR))
    assert result.people[0].affiliations[0].kind is AffiliationKind.ADVISOR


# --- rule 9 / 11: channels ----------------------------------------------------------


def test_channel_in_two_cards_attaches_to_neither():
    shared = "team-lead@acme.com"
    result = resolve(
        card("Jane Doe", "CEO", channels=(email(shared),)),
        card("Ola Nordmann", "CTO", channels=(email(shared),)),
    )
    assert len(result.people) == 2
    assert all(person.channels == () for person in result.people)
    assert result.counters.channels_shared == 1


def test_channel_shared_with_an_ambiguous_name_is_not_given_to_the_other():
    shared = "jsmith@acme.com"
    result = resolve(
        card("John Smith", "Engineer", channels=(email(shared),)),
        card("John Smith", "Sales Lead", channels=(email(shared),)),
        card("Jane Doe", "CEO", channels=(email(shared),)),
    )
    (jane,) = result.people
    assert jane.channels == ()


def test_ambiguous_identity_never_acquires_a_channel():
    """Every ambiguity path, combined with channels on every card: no
    resolved person may ever carry a channel from a rejected name's cards."""
    rng = random.Random(11)
    titles = ["Software Engineer", "Sales Director", "CEO", "Designer", None, "Wizard"]
    names = ["John Smith", "Jane Doe", "Ola Nordmann"]
    for _ in range(400):
        cards = []
        for index in range(rng.randint(1, 6)):
            name = rng.choice(names)
            page = rng.choice(["https://acme.com/team", "https://acme.com/about"])
            address = f"{name.split()[0].lower()}{index}@acme.com"
            cards.append(
                card(name, rng.choice(titles), page=page, channels=(email(address, page),))
            )
        result = resolve(*cards)
        rejected = {item.name_key for item in result.rejected}
        rejected_addresses = {
            channel.value_key
            for item in cards
            if name_key(item.display_name) in rejected
            for channel in item.channels
        }
        for person in result.people:
            assert person.name_key not in rejected
            assert not {c.value_key for c in person.channels} & rejected_addresses


def test_more_channels_than_plausible_attaches_none():
    channels = tuple(email(f"jane{i}@acme.com") for i in range(4))
    result = resolve(card("Jane Doe", "CEO", channels=channels))
    assert result.people[0].channels == ()
    assert result.counters.channels_over_limit == 1


def test_evidence_capped_per_revision():
    cards = [card("Jane Doe", "CEO", excerpt=f"Jane Doe CEO {i}") for i in range(5)]
    result = resolve(*cards)
    assert len(result.people[0].affiliations[0].evidence) == 2


def test_resolution_is_deterministic_under_reordering():
    cards = [
        card("Jane Doe", "CEO", channels=(email("jane@acme.com"),)),
        card("Ola Nordmann", "CTO"),
        card("John Smith", "Engineer"),
        card("John Smith", "Sales Lead"),
        card("Jane Doe", "Co-founder & CEO", page="https://acme.com/about"),
    ]
    expected = resolve(*cards)
    rng = random.Random(3)
    for _ in range(50):
        shuffled = cards[:]
        rng.shuffle(shuffled)
        assert resolve(*shuffled) == expected


# --- rule 4: against stored state ----------------------------------------------------


def existing(**roles):
    return ExistingState(roles=roles)


def test_new_role_in_same_function_is_accepted():
    result = resolve(card("Jane Doe", "VP Engineering"))
    state = existing(**{name_key("Jane Doe"): [ExistingRole(STAFF, RoleFunction.ENGINEERING, NOW)]})
    checked = check_against_existing(result, state, now=NOW, current_window=WINDOW)
    assert len(checked.people) == 1


def test_conflicting_function_with_current_stored_role_is_quarantined():
    result = resolve(card("John Smith", "Sales Director", channels=(email("js@acme.com"),)))
    stored = [ExistingRole(STAFF, RoleFunction.ENGINEERING, NOW - timedelta(days=10))]
    checked = check_against_existing(
        result, existing(**{name_key("John Smith"): stored}), now=NOW, current_window=WINDOW
    )
    assert checked.people == ()
    assert checked.rejected[0].reason is IdentityRejection.CONFLICTS_WITH_EXISTING
    assert checked.counters.names_rejected == 1


def test_role_change_accepted_once_old_role_is_no_longer_current():
    result = resolve(card("John Smith", "Sales Director"))
    stored = [ExistingRole(STAFF, RoleFunction.ENGINEERING, NOW - WINDOW - timedelta(seconds=1))]
    checked = check_against_existing(
        result, existing(**{name_key("John Smith"): stored}), now=NOW, current_window=WINDOW
    )
    assert len(checked.people) == 1


def test_role_change_accepted_once_person_no_longer_listed():
    result = resolve(card("John Smith", "Sales Director"))
    key = name_key("John Smith")
    state = ExistingState(
        roles={key: [ExistingRole(STAFF, RoleFunction.ENGINEERING, NOW)]},
        no_longer_listed=frozenset({key}),
    )
    assert check_against_existing(result, state, now=NOW, current_window=WINDOW).people


def test_stored_role_of_other_kind_does_not_conflict():
    result = resolve(card("Jane Doe", "Software Engineer"))
    stored = [ExistingRole(BOARD, RoleFunction.EXECUTIVE, NOW)]
    checked = check_against_existing(
        result, existing(**{name_key("Jane Doe"): stored}), now=NOW, current_window=WINDOW
    )
    assert len(checked.people) == 1


def test_channel_owned_by_another_person_quarantines_the_whole_name():
    result = resolve(card("Jane Doe", "CEO", channels=(email("ceo@acme.com"),)))
    state = ExistingState(
        channel_owners={(ChannelKind.EMAIL, "ceo@acme.com"): name_key("Ola Nordmann")}
    )
    checked = check_against_existing(result, state, now=NOW, current_window=WINDOW)
    assert checked.people == ()
    assert checked.rejected[0].reason is IdentityRejection.CHANNEL_OWNED_BY_OTHER


def test_channel_already_owned_by_same_person_is_fine():
    result = resolve(card("Jane Doe", "CEO", channels=(email("jane@acme.com"),)))
    state = ExistingState(
        channel_owners={(ChannelKind.EMAIL, "jane@acme.com"): name_key("Jane Doe")}
    )
    assert check_against_existing(result, state, now=NOW, current_window=WINDOW).people


def test_name_change_is_a_new_identity_never_linked():
    result = resolve(card("Mary Jones", "CFO"))
    state = existing(**{name_key("Mary Smith"): [ExistingRole(STAFF, RoleFunction.FINANCE, NOW)]})
    checked = check_against_existing(result, state, now=NOW, current_window=WINDOW)
    (person,) = checked.people
    assert person.name_key == name_key("Mary Jones") != name_key("Mary Smith")


def test_same_name_on_another_domain_is_a_different_person():
    here = resolve_people([card("Jane Doe", "CEO")], domain="acme.com").people[0]
    there = resolve_people(
        [card("Jane Doe", "CEO", page="https://globex.com/team")], domain="globex.com"
    ).people[0]
    assert (here.domain, here.name_key) != (there.domain, there.name_key)
