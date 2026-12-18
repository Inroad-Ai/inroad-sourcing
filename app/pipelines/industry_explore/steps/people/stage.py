"""Step 4c: people worth following, read through the people collector's own
read path (app/services/people_api.py), so opt-outs, suppression and
currency rules all apply. Only for today's watch list, and only while
people reads are on. Same list for every user: sourcing never learns who
follows whom."""

from __future__ import annotations

import logging

from app.core.errors import AppError
from app.core.logging import exception_fields
from app.core.settings import settings
from app.pipelines.industry_explore.core.state import RefreshState
from app.pipelines.industry_explore.db.sessions import Sessions
from app.pipelines.industry_explore.schemas.package import Person
from app.pipelines.industry_explore.shared.text import stable_key
from app.pipelines.industry_explore.steps.moving.rules import watch_list
from app.pipelines.industry_explore.steps.people.rules import pick, why
from app.services import people_api
from app.services.people_config import PeopleFlags

logger = logging.getLogger(__name__)
PEOPLE_PAGE = 50


class PeopleStage:
    name = "people"
    required = False

    def __init__(self, sessions: Sessions) -> None:
        self._sessions = sessions

    async def run(self, state: RefreshState) -> None:
        if not PeopleFlags.from_settings(settings).read:
            state.notes.append("People reads are off, so the people tab stays hidden.")
            return
        watched = state.watched or watch_list(
            state.companies,
            run_date=state.run_date,
            active=state.policy.active_companies_per_day,
            rotation=state.policy.rotation_companies_per_day,
        )
        by_domain = {c.domain: c for c in state.companies}
        people: list[Person] = []
        async with self._sessions() as db:
            for domain in watched:
                company = by_domain.get(domain)
                if company is None:
                    continue
                try:
                    page = await people_api.read_company_people(
                        db, domain=domain, limit=PEOPLE_PAGE, cursor=None
                    )
                except AppError:
                    continue  # suppressed, unreadable, or reads paused
                except Exception as exc:  # noqa: BLE001 - one company never stops the rest
                    logger.warning(
                        "industry_refresh.people_failed",
                        extra={
                            "extra_fields": {
                                "industry": state.industry.slug,
                                **exception_fields(exc),
                            }
                        },
                    )
                    continue
                kept = 0
                for person in page.people:
                    picked = pick(person)
                    if picked is None:
                        continue
                    kind, role, url = picked
                    people.append(
                        Person(
                            key=stable_key("person", domain, person.id),
                            name=person.display_name,
                            role=role,
                            kind=kind,
                            domain=domain,
                            company_name=company.name,
                            why=why(kind, role, company.name, company.problem),
                            source_url=url,
                        )
                    )
                    kept += 1
                    if kept >= state.policy.max_people_per_company:
                        break
        state.people = people
