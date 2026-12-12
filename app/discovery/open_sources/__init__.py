"""Free, keyless open-data sources for new-company leads. Each module is pure
(builds requests, parses bodies); app/services/open_source_intake.py runs them
and app/jobs/open_source_intakes.py schedules them."""

from app.discovery.open_sources.dev_platforms import NPM_PACKAGES, PYPI_PACKAGES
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
    CRATES_IO,
    EF_PORTFOLIO,
    REMOTEOK_JOBS,
    REMOTIVE_JOBS,
    RUBYGEMS,
    WIKIDATA_FOUNDERS,
)
from app.discovery.open_sources.platforms import ITUNES_APPS, WHOISDS_DOMAINS
from app.discovery.open_sources.registers import (
    CZECH_ARES,
    ESTONIA_ARIREGISTER,
    FINLAND_PRH,
    NORWAY_BRREG,
)
from app.discovery.open_sources.regulators import CLINICALTRIALS, EU_TED, FDA_510K
from app.discovery.open_sources.signals_misc import ATS_BOARD_LIST, EIC_ACCELERATOR

ALL_SOURCES = (
    NORWAY_BRREG,
    FINLAND_PRH,
    CZECH_ARES,
    ESTONIA_ARIREGISTER,
    GLEIF_LEI,
    EU_CORDIS,
    US_USASPENDING,
    CLINICALTRIALS,
    FDA_510K,
    EU_TED,
    ITUNES_APPS,
    WHOISDS_DOMAINS,
    FRANCE_INSEE,
    ISRAEL_COMPANIES,
    EIC_ACCELERATOR,
    ATS_BOARD_LIST,
    PYPI_PACKAGES,
    NPM_PACKAGES,
    NIH_SMALL_BUSINESS,
    INNOVATE_UK_GRANTS,
    WIKIDATA_FOUNDERS,
    EF_PORTFOLIO,
    REMOTIVE_JOBS,
    REMOTEOK_JOBS,
    CRATES_IO,
    RUBYGEMS,
    JOBBOARD_DEUTSCHLAND,
    *JOB_FEEDS,
)
