"""Free, keyless open-data sources for new-company leads. Each module is pure
(builds requests, parses bodies); app/services/open_source_intake.py runs them
and app/jobs/open_source_intakes.py schedules them."""

from app.discovery.open_sources.funding import EU_CORDIS, GLEIF_LEI, US_USASPENDING
from app.discovery.open_sources.grants import (
    INNOVATE_UK_GRANTS,
    NIH_SMALL_BUSINESS,
)
from app.discovery.open_sources.insee_sirene import FRANCE_INSEE
from app.discovery.open_sources.israel_companies import ISRAEL_COMPANIES
from app.discovery.open_sources.job_boards import JOBBOARD_DEUTSCHLAND
from app.discovery.open_sources.job_feeds import JOB_FEEDS
from app.discovery.open_sources.people_sources import (
    REMOTEOK_JOBS,
    REMOTIVE_JOBS,
    WIKIDATA_FOUNDERS,
)
from app.discovery.open_sources.registers import (
    CZECH_ARES,
    ESTONIA_ARIREGISTER,
    FINLAND_PRH,
    NORWAY_BRREG,
)
from app.discovery.open_sources.regulators import EU_TED
from app.discovery.open_sources.signals_misc import ATS_BOARD_LIST, EIC_ACCELERATOR

ALL_SOURCES = (
    NORWAY_BRREG,
    FINLAND_PRH,
    CZECH_ARES,
    ESTONIA_ARIREGISTER,
    GLEIF_LEI,
    EU_CORDIS,
    US_USASPENDING,
    EU_TED,
    FRANCE_INSEE,
    ISRAEL_COMPANIES,
    EIC_ACCELERATOR,
    ATS_BOARD_LIST,
    NIH_SMALL_BUSINESS,
    INNOVATE_UK_GRANTS,
    WIKIDATA_FOUNDERS,
    REMOTIVE_JOBS,
    REMOTEOK_JOBS,
    JOBBOARD_DEUTSCHLAND,
    *JOB_FEEDS,
)
