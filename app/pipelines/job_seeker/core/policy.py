"""Limits and names for the opportunity index. One place, so a change is one
edit and a test can pin it."""

from __future__ import annotations

from datetime import timedelta

PROJECT_JOB_NAME = "project_opportunities"
PROJECT_JOB_ID = "project-opportunities"
# Off the other crons' minutes.
PROJECT_CRON_MINUTES = frozenset(range(6, 60, 10))
PROJECT_JOB_TIMEOUT_SECONDS = 540
# One run stops starting new batches after this long, so a backfill spreads
# over several runs instead of holding a worker.
PROJECT_RUN_BUDGET_SECONDS = 420
PROJECT_BATCH_SIZE = 1000
# Every run re-reads this far behind its saved position. Rows are dated by
# when their scan began, and scans commit out of order: a slow scan's rows can
# land behind a position a faster one already moved past. Longer than any scan.
PROJECT_LOOKBACK = timedelta(hours=2)
# One projection at a time (the cron and a hand-run coverage report alike).
PROJECT_LOCK_KEY = 7_401_220_611

# Expired rows are kept this long (for "why did this disappear"), then deleted.
EXPIRED_KEPT_FOR = timedelta(days=30)

SEARCH_MAX_ROLES = 4
SEARCH_MAX_KEYWORDS = 6
SEARCH_MAX_LOCATIONS = 2
SEARCH_MAX_RELOCATION_PLACES = 8
SEARCH_DEFAULT_LIMIT = 30
SEARCH_MAX_LIMIT = 100
# Evidence rows read per company wanted, before they are grouped and ranked.
SEARCH_ROWS_PER_COMPANY = 6
# Early signals (funding) are never shown for a company with nothing else,
# unless the caller asks; then at most this many.
SEARCH_MAX_EARLY_ONLY = 10
