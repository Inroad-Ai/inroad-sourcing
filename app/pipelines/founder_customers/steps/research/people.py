"""Who works at each customer, from the people collector we already have
(app/services/company_people.py): it reads a company's team and leadership
pages with our own fetcher, finds names, job titles and published emails,
and respects opt-outs and deletion. This step starts a run for a company's
domain inside this process, then reads the result back through
read_company_people, which hides anyone who opted out.

What is kept here is the job title and whether the person has a published
email, with the person's id. Names and emails stay in the people tables, so
an opt-out or deletion still works and nothing personal reaches the model, a
log or a search result."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Protocol
from uuid import UUID

from app.core.errors import AppError
from app.core.settings import settings
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.db.sessions import Sessions
from app.pipelines.founder_customers.shared.site_lists import NOT_COMPETITOR_DOMAINS
from app.pipelines.founder_customers.shared.text import domain_of
from app.pipelines.founder_customers.steps.research.employers import works_elsewhere
from app.pipelines.founder_customers.steps.research.titles import looks_like_a_title
from app.services.company_people import CompanyPeopleService
from app.services.people_api import read_company_people
from app.services.people_config import PeopleFlags, load_keyring
from app.services.people_dispatch import create_inline_run

logger = logging.getLogger(__name__)

PEOPLE_OFF_NOTE = "People were not looked up, because people collection is turned off."


@dataclass(frozen=True)
class Staff:
    person_id: UUID
    title: str
    has_email: bool
    # How senior the title is, from the collector's own title reading.
    seniority: str = ""


@dataclass(frozen=True)
class CompanyStaff:
    staff: tuple[Staff, ...]
    shared_inbox: bool

    @property
    def found(self) -> bool:
        return bool(self.staff) or self.shared_inbox


# Told about one company as soon as it was looked up, or left out (None).
OnCompany = Callable[[int, "CompanyStaff | None"], None]


class PeopleReader(Protocol):
    """Reads the people of each company by number."""

    @property
    def available(self) -> bool: ...

    async def read_all(
        self, domains: Mapping[int, str], *, seconds: float, on_read: OnCompany | None = None
    ) -> dict[int, CompanyStaff]: ...

    def usage(self) -> dict[str, int]: ...


def _staff_from(task: asyncio.Task[CompanyStaff | None]) -> CompanyStaff | None:
    return None if task.cancelled() or task.exception() else task.result()


def _tell(on_read: OnCompany, number: int, task: asyncio.Task[CompanyStaff | None]) -> None:
    on_read(number, _staff_from(task))


def people_enabled() -> bool:
    flags = PeopleFlags.from_settings(settings)
    return flags.collection and flags.first_party and flags.read


def staff_of(response) -> CompanyStaff:  # noqa: ANN001 - CompanyPeopleResponse, read-only
    """Job titles and email flags of the staff, without names or emails. Board
    members and advisors are not who a product is sold to."""
    staff: list[Staff] = []
    for person in response.people:
        role = next(
            (
                r
                for a in person.affiliations
                if a.kind == "staff"
                for r in a.roles
                if looks_like_a_title(r.title)
            ),
            None,
        )
        if role is None:
            continue
        staff.append(
            Staff(
                person_id=person.id,
                title=role.title,
                has_email=any(c.kind == "email" for c in person.channels),
                seniority=role.seniority,
            )
        )
    shared = any(c.kind == "email" for c in response.company_channels)
    return CompanyStaff(tuple(staff), shared)


def staff_here(company: CompanyStaff | None, own_names: Sequence[str]) -> tuple[Staff, ...]:
    """Without the people whose title names another employer: a customer or an
    investor the site quotes."""
    if company is None:
        return ()
    return tuple(p for p in company.staff if not works_elsewhere(p.title, own_names))


class PeopleCollector:
    def __init__(
        self,
        sessions: Sessions,
        policy: CustomerSearchPolicy,
        search_id: str,
        service: Callable[[], CompanyPeopleService] | None = None,
    ) -> None:
        self._sessions = sessions
        self._policy = policy
        self._search_id = search_id
        self._service = service or self._real_service
        self.companies = 0
        self.skipped = 0
        self.people = 0

    @property
    def available(self) -> bool:
        return people_enabled()

    def usage(self) -> dict[str, int]:
        return {
            "people_companies": self.companies,
            "people_skipped": self.skipped,
            "people_found": self.people,
        }

    def _real_service(self) -> CompanyPeopleService:
        return CompanyPeopleService(session_factory=self._sessions, keyring=load_keyring(settings))

    async def read_all(
        self, domains: Mapping[int, str], *, seconds: float, on_read: OnCompany | None = None
    ) -> dict[int, CompanyStaff]:
        """The people of each company within `seconds` for all, the best
        ranked first, a few at a time. A slow or broken company costs only
        itself."""
        gate = asyncio.Semaphore(self._policy.people_at_once)
        wanted = {n: d for n, d in sorted(domains.items()) if self._worth_reading(d)}
        self.skipped += len(domains) - len(wanted)
        if on_read is not None:
            for number in domains.keys() - wanted.keys():
                on_read(number, None)

        async def one(domain: str) -> CompanyStaff | None:
            async with gate:
                return await self._company(domain)

        tasks = {number: asyncio.create_task(one(domain)) for number, domain in wanted.items()}
        if on_read is not None:
            for number, task in tasks.items():
                task.add_done_callback(partial(_tell, on_read, number))
        if not tasks:
            return {}
        try:
            await asyncio.wait(tasks.values(), timeout=seconds)
        finally:
            for task in tasks.values():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        found: dict[int, CompanyStaff] = {}
        for number, task in tasks.items():
            result = _staff_from(task)
            if result is not None:
                found[number] = result
        self.companies += len(found)
        self.skipped += len(tasks) - len(found)
        self.people += sum(len(c.staff) for c in found.values())
        return found

    @staticmethod
    def _worth_reading(domain: str) -> bool:
        """A shared site (GitHub, Facebook) lists people who are not the
        customer's."""
        return (domain_of(domain) or "") not in NOT_COMPETITOR_DOMAINS

    async def _company(self, domain: str) -> CompanyStaff | None:
        try:
            async with self._sessions() as db:
                run = await create_inline_run(
                    db, request_id=f"customer-search/{self._search_id}/{domain}", domain=domain
                )
            await self._service().run(run.id)
            async with self._sessions() as db:
                response = await read_company_people(
                    db, domain=domain, limit=self._policy.people_read_limit, cursor=None
                )
        except AppError as exc:
            # An opted-out company, an unusable domain, people turned off.
            logger.info(
                "customer_search.people_refused", extra={"extra_fields": {"code": exc.code}}
            )
            return None
        except Exception as exc:  # noqa: BLE001 - people are a bonus, never a failed search
            logger.warning(
                "customer_search.people_failed",
                extra={"extra_fields": {"error": type(exc).__name__}},
            )
            return None
        return staff_of(response)
