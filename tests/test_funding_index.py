"""The funding index (app/domain/funding.py, app/services/funding_index.py):
reading a round from a report's words, and building and reading rounds
from funding signals against real Postgres. Every signal is synthetic;
each test is rolled back."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import job_ingest as job_ingest_db
from app.db.signal_ingest import ApplyTally, observe_claim, observe_source
from app.domain.funding import read_round, same_round
from app.domain.job_board import BoardDiscoverySource, BoardRef, JobProvider, WorkplaceType
from app.models.company_signal import CompanySignal
from app.pipelines.founder_customers.db import company_leads
from app.services import funding_index
from tests.ats_helpers import discovered, job, scan
from tests.hn_helpers import savepoint_sessions
from tests.signal_helpers import (
    candidate,
    excerpt,
    first_party_identity,
    first_party_item,
    published,
    sha,
)

TODAY = datetime.now(UTC).date()

# --- reading a round ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("words", "stage", "amount"),
    [
        ("Acme raises $40M Series B", "Series B", 40_000_000),
        ("Acme closes $12.5 million seed round", "Seed", 12_500_000),
        ("Acme announces $1.2B Series F extension", "Series F extension", 1_200_000_000),
        ("Acme raises pre-seed funding", "Pre-seed", None),
        ("Supabase Series F", "Series F", None),
        ("Acme raises EUR 8M", None, None),
        ("Acme targets a $2 trillion market", None, None),
    ],
)
def test_a_reports_own_words_give_the_stage_and_dollar_amount(words, stage, amount):
    facts = read_round(words)
    assert (facts.stage, facts.amount_usd) == (stage, amount)


@pytest.mark.parametrize(
    ("gap_days", "first", "second", "same"),
    [
        (10, 40_000_000, 42_000_000, True),
        (10, 40_000_000, None, True),
        (10, 40_000_000, 100_000_000, False),
        (60, 40_000_000, 40_000_000, False),
    ],
)
def test_two_reports_are_one_round_when_dates_and_amounts_agree(gap_days, first, second, same):
    on = date(2026, 10, 1)
    assert same_round(on, first, on + timedelta(days=gap_days), second) is same


# --- building and reading rounds ------------------------------------------------------


async def report(
    db: AsyncSession, *, domain: str, title: str, day: date, slug: str | None = None
) -> uuid.UUID:
    """A first-party funding signal for `domain`, published on `day`."""
    slug = slug or uuid.uuid4().hex[:8]
    revision = sha(f"{domain}-{slug}")
    source = first_party_item(
        url=f"https://{domain}/news/{slug}",
        normalized_url=f"https://{domain}/news/{slug}",
        publisher_host=domain,
        title=title,
        revision_hash=revision,
        published_at=published(day),
    )
    claim = candidate(
        domain=domain,
        identity=first_party_identity(domain=domain, company_site=domain),
        source=source,
        title=title,
        evidence=(excerpt(text=title, revision_hash=revision),),
    )
    now = datetime.now(UTC)
    head = await observe_source(db, source, attempt_id=None, now=now, tally=ApplyTally())
    signal_id = await observe_claim(
        db, claim, head, attempt_id=None, run_id=None, tally=ApplyTally()
    )
    await db.flush()
    assert signal_id is not None
    return signal_id


def a_domain() -> str:
    return f"f{uuid.uuid4().hex[:10]}.com"


async def ours(db: AsyncSession, domains: set[str]):
    page = await funding_index.list_rounds(
        db, since=TODAY - timedelta(days=400), limit=100, cursor=None
    )
    return [item for item in page.items if item.domain in domains]


async def test_two_reports_of_one_round_become_one_round_with_both_sources(db_session):
    domain = a_domain()
    await report(
        db_session, domain=domain, title="Acme raises $40M Series B", day=TODAY - timedelta(days=5)
    )
    await report(
        db_session, domain=domain, title="Acme closes Series B", day=TODAY - timedelta(days=2)
    )

    await funding_index.refresh(savepoint_sessions(db_session))

    (round_,) = await ours(db_session, {domain})
    assert (round_.stage, round_.amount_usd) == ("Series B", 40_000_000)
    assert round_.announced_on == TODAY - timedelta(days=5)
    assert round_.date_basis == "publication"
    assert len(round_.sources) == 2


async def test_customer_search_reads_the_newest_round_and_its_page(db_session):
    domain = a_domain()
    await report(
        db_session, domain=domain, title="Acme raises $5M seed", day=TODAY - timedelta(days=600)
    )
    await report(
        db_session,
        domain=domain,
        title="Acme raises $40M Series A",
        day=TODAY - timedelta(days=10),
        slug="series-a",
    )
    await funding_index.refresh(savepoint_sessions(db_session))

    found = await company_leads.latest_rounds(db_session, domains=[domain, a_domain()])

    assert list(found) == [domain]
    newest = found[domain]
    assert (newest.stage, newest.amount_usd) == ("Series A", 40_000_000)
    assert newest.reported_on == TODAY - timedelta(days=10)
    assert newest.url == f"https://{domain}/news/series-a"


async def test_rounds_far_apart_stay_separate_newest_first(db_session):
    domain = a_domain()
    await report(
        db_session, domain=domain, title="Acme raises $5M seed", day=TODAY - timedelta(days=300)
    )
    await report(
        db_session, domain=domain, title="Acme raises $40M Series A", day=TODAY - timedelta(days=10)
    )
    await funding_index.refresh(savepoint_sessions(db_session))
    rounds = await ours(db_session, {domain})
    assert [r.stage for r in rounds] == ["Series A", "Seed"]


async def test_refreshing_again_adds_nothing(db_session):
    domain = a_domain()
    await report(db_session, domain=domain, title="Acme raises $40M Series B", day=TODAY)
    sessions = savepoint_sessions(db_session)
    await funding_index.refresh(sessions)
    again = await funding_index.refresh(sessions)
    assert again.read == 0
    assert len(await ours(db_session, {domain})) == 1


async def test_an_invalidated_report_takes_its_round_off_the_list(db_session):
    domain = a_domain()
    signal_id = await report(
        db_session, domain=domain, title="Acme raises $40M Series B", day=TODAY
    )
    await funding_index.refresh(savepoint_sessions(db_session))
    await db_session.execute(text("SET LOCAL session_replication_role = replica"))
    await db_session.execute(
        update(CompanySignal)
        .where(CompanySignal.id == signal_id)
        .values(lifecycle_status="invalidated", invalidation_reason="source_removed")
    )
    await db_session.execute(text("SET LOCAL session_replication_role = DEFAULT"))
    assert await ours(db_session, {domain}) == []


async def test_a_round_lists_the_companys_open_roles(db_session):
    domain = a_domain()
    await report(db_session, domain=domain, title="Acme raises $40M Series B", day=TODAY)
    await funding_index.refresh(savepoint_sessions(db_session))
    ref = BoardRef(provider=JobProvider.GREENHOUSE, token=domain.split(".")[0])
    await job_ingest_db.apply_board_scan(
        db_session,
        research_run_id=None,
        domain=domain,
        board=discovered(ref, BoardDiscoverySource.CAREERS_PAGE_LINK, f"https://{domain}/careers"),
        scan=scan(
            [
                job(
                    "1",
                    "Backend Engineer",
                    locations=("Remote",),
                    workplace_type=WorkplaceType.REMOTE,
                )
            ],
            ref=ref,
            observed_at=datetime.now(UTC),
        ),
    )
    (round_,) = await ours(db_session, {domain})
    assert [(role.title, role.workplace_type) for role in round_.open_roles] == [
        ("Backend Engineer", "remote")
    ]


async def test_a_bad_cursor_is_refused(db_session):
    with pytest.raises(Exception, match="cursor"):
        await funding_index.list_rounds(db_session, since=None, limit=10, cursor="%%%")


async def test_rounds_can_be_limited_to_some_companies(db_session):
    from app.db import funding_rounds as rounds_db

    rows = await rounds_db.list_rounds(
        db_session, since=date(2000, 1, 1), after=None, limit=10, domains=["nobody.example"]
    )

    assert rows == []
