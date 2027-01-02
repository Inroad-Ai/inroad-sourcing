"""SQL for the admin view. Counts, states and timestamps only: no page text,
no contact details, nothing tied to a person using Introlee."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_panel.reasons import with_text
from app.db.transaction_limits import bound_waits
from app.domain.job_board import PersistencePolicy

# Each run table and what it is for. All have status, error_code, created_at,
# started_at and completed_at.
RUN_TABLES = {
    "research_runs": "Company research",
    "company_discovery_runs": "Company discovery (matching)",
    "customer_searches": "Customer searches",
    "product_reads": "Product website reads",
    "people_searches": "People searches",
    "industry_refreshes": "Industry refreshes",
    "people_runs": "People collection",
    "signal_runs": "Signal collection",
}
_WITH_DOMAIN = {"research_runs", "people_runs", "signal_runs"}
_WITHOUT_CALLER = {"people_runs", "signal_runs", "industry_refreshes"}

# Each intake table: (label, freshness column, extra filter).
INTAKES: list[tuple[str, str, str, str]] = [
    ("job_postings", "Job postings on known boards", "last_seen_at", "status = 'open'"),
    ("job_board_scans", "Job board scans", "observed_at", "TRUE"),
    ("funding_rounds", "Funding rounds", "created_at", "TRUE"),
    ("portfolio_entries", "Investor portfolios", "last_seen_at", "gone_at IS NULL"),
    ("company_signals", "Company signals", "last_observed_at", "lifecycle_status = 'active'"),
    ("signal_source_items", "Signal source items", "created_at", "TRUE"),
    ("web_pages", "Pages read by live search", "read_at", "TRUE"),
    ("web_findings", "Facts saved from live search", "created_at", "TRUE"),
    ("uk_licensed_sponsors", "UK visa sponsor register", "loaded_at", "TRUE"),
    ("persons", "Public people records", "created_at", "TRUE"),
]


async def start_read(db: AsyncSession, limits: PersistencePolicy) -> None:
    """Makes this transaction read-only and bounds each of its statements."""
    await bound_waits(db, limits)
    await db.execute(text("SET TRANSACTION READ ONLY"))


async def run_stats(db: AsyncSession, table: str, start: datetime) -> dict[str, Any]:
    sql = text(
        f"""
        SELECT count(*) AS total,
          count(*) FILTER (WHERE status = 'completed') AS succeeded,
          count(*) FILTER (WHERE status = 'failed') AS failed,
          count(*) FILTER (WHERE status IN ('pending', 'running')) AS active,
          max(completed_at) FILTER (WHERE status = 'completed') AS last_success,
          max(created_at) AS last_created,
          percentile_cont(0.5) WITHIN GROUP (
            ORDER BY extract(epoch FROM completed_at - started_at)) AS p50_seconds
        FROM sourcing.{table} WHERE created_at >= :start
        """
    )
    row = (await db.execute(sql, {"start": start})).mappings().one()
    errors = text(
        f"""
        SELECT coalesce(error_code, 'unknown') AS code, count(*) AS n, max(created_at) AS last
        FROM sourcing.{table} WHERE status = 'failed' AND created_at >= :start
        GROUP BY 1 ORDER BY 2 DESC LIMIT 10
        """
    )
    statuses = text(
        f"SELECT status, count(*) FROM sourcing.{table} WHERE created_at >= :start GROUP BY 1"
    )
    return {
        **dict(row),
        "errors": with_text(
            [dict(r) for r in (await db.execute(errors, {"start": start})).mappings()]
        ),
        "statuses": {r[0]: int(r[1]) for r in (await db.execute(statuses, {"start": start})).all()},
    }


# Which attempts explain a failed run: (attempt table, its run column).
ATTEMPTS = {
    "signal_runs": ("signal_provider_attempts", "signal_run_id"),
    "people_runs": ("people_provider_attempts", "people_run_id"),
}


async def run_reasons(db: AsyncSession, table: str, start: datetime) -> list[dict[str, Any]]:
    """Why runs failed, source by source: a run's own code only says that
    every source did. `companies` are the three latest it happened to."""
    if table not in ATTEMPTS:
        return []
    attempts, run_id = ATTEMPTS[table]
    sql = text(
        f"""
        SELECT a.provider, coalesce(a.failure_code, 'unknown') AS code,
               count(DISTINCT r.id) AS n, max(r.created_at) AS last,
               (array_agg(a.domain ORDER BY r.created_at DESC))[1:3] AS companies
        FROM sourcing.{table} r JOIN sourcing.{attempts} a ON a.{run_id} = r.id
        WHERE r.status = 'failed' AND r.created_at >= :start AND a.outcome = 'failed'
        GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 20
        """
    )
    return [dict(r) for r in (await db.execute(sql, {"start": start})).mappings()]


# A run whose worker died keeps 'running'; no intake may run for longer than this.
_INTAKE_RUNS = """
    SELECT source, started_at, finished_at, counts,
      CASE WHEN status = 'running' AND started_at < now() - interval '2 hours'
           THEN 'failed' ELSE status END AS status,
      CASE WHEN status = 'running' AND started_at < now() - interval '2 hours'
           THEN 'stopped' ELSE reason END AS reason
    FROM sourcing.intake_runs
"""


async def intake_run_stats(db: AsyncSession, start: datetime) -> dict[str, dict[str, Any]]:
    """Counts since `start`; the last run and last success whenever they were."""
    sql = text(
        f"""
        WITH runs AS ({_INTAKE_RUNS})
        SELECT source,
          count(*) FILTER (WHERE started_at >= :start) AS runs,
          count(*) FILTER (WHERE started_at >= :start AND status = 'succeeded') AS succeeded,
          count(*) FILTER (WHERE started_at >= :start AND status = 'partial') AS partial,
          count(*) FILTER (WHERE started_at >= :start AND status = 'failed') AS failed,
          max(started_at) AS last_started_at,
          (array_agg(status ORDER BY started_at DESC))[1] AS last_status,
          (array_agg(reason ORDER BY started_at DESC))[1] AS last_reason,
          (array_agg(counts ORDER BY started_at DESC))[1] AS last_counts,
          max(finished_at) FILTER (WHERE status IN ('succeeded', 'partial')) AS last_success_at
        FROM runs GROUP BY source
        """
    )
    rows = (await db.execute(sql, {"start": start})).mappings()
    return {r["source"]: {k: v for k, v in r.items() if k != "source"} for r in rows}


async def scheduled_intake_history(
    db: AsyncSession, timeouts: dict[str, float]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Reuse intake history; cap recent rows per source rather than across sources."""
    import json

    base = """
      SELECT id, source, counts, started_at, finished_at,
        CASE WHEN status = 'running'
                  AND started_at + make_interval(secs =>
                    (CAST(:timeouts AS jsonb) ->> source)::double precision + 30) <= now()
             THEN 'interrupted'
             WHEN status = 'partial' THEN 'failed' ELSE status END AS status,
        CASE WHEN status = 'running'
                  AND started_at + make_interval(secs =>
                    (CAST(:timeouts AS jsonb) ->> source)::double precision + 30) <= now()
             THEN 'worker_interrupted' ELSE reason END AS error_code
      FROM sourcing.intake_runs
      WHERE started_at >= now() - interval '30 days'
        AND CAST(:timeouts AS jsonb) ? source
    """
    params = {"timeouts": json.dumps(timeouts)}
    recent = (
        (
            await db.execute(
                text(f"""
      WITH runs AS ({base}), ranked AS (
        SELECT *, row_number() OVER (PARTITION BY source ORDER BY started_at DESC) AS rank
        FROM runs
      ) SELECT * FROM ranked WHERE rank <= 50 ORDER BY started_at DESC
    """),
                params,
            )
        )
        .mappings()
        .all()
    )
    daily = (
        (
            await db.execute(
                text(f"""
      WITH runs AS ({base})
      SELECT source, (started_at AT TIME ZONE 'UTC')::date AS day, status, count(*) AS n
      FROM runs GROUP BY 1, 2, 3
    """),
                params,
            )
        )
        .mappings()
        .all()
    )
    stats = (
        (
            await db.execute(
                text(f"""
      WITH runs AS ({base})
      SELECT source, status, count(*) FILTER (WHERE started_at >= now() - interval '1 day') AS n,
        max(finished_at) FILTER (WHERE status = 'succeeded') AS last_success_at,
        min(started_at) AS history_started_at
      FROM runs GROUP BY 1, 2
    """),
                params,
            )
        )
        .mappings()
        .all()
    )
    return [dict(row) for row in recent], [dict(row) for row in daily], [dict(row) for row in stats]


async def intake_run_reasons(db: AsyncSession, start: datetime) -> dict[str, list[dict[str, Any]]]:
    sql = text(
        f"""
        WITH runs AS ({_INTAKE_RUNS})
        SELECT source AS owner, coalesce(reason, 'unknown') AS code, count(*) AS n,
               max(started_at) AS last
        FROM runs WHERE started_at >= :start AND status IN ('failed', 'partial')
        GROUP BY 1, 2 ORDER BY 3 DESC
        """
    )
    return _by_owner((await db.execute(sql, {"start": start})).mappings())


async def attempt_stats(db: AsyncSession, table: str, start: datetime) -> dict[str, dict[str, Any]]:
    sql = text(
        f"""
        SELECT provider,
          count(*) AS runs,
          count(*) FILTER (WHERE outcome IN ('succeeded', 'no_sources')) AS succeeded,
          count(*) FILTER (WHERE outcome = 'partial') AS partial,
          count(*) FILTER (WHERE outcome = 'failed') AS failed,
          max(recorded_at) AS last_started_at,
          (array_agg(outcome ORDER BY recorded_at DESC))[1] AS last_status,
          (array_agg(failure_code ORDER BY recorded_at DESC))[1] AS last_reason,
          max(recorded_at) FILTER (WHERE outcome <> 'failed') AS last_success_at
        FROM sourcing.{table} WHERE recorded_at >= :start GROUP BY provider
        """
    )
    rows = (await db.execute(sql, {"start": start})).mappings()
    return {r["provider"]: {k: v for k, v in r.items() if k != "provider"} for r in rows}


async def attempt_reasons(
    db: AsyncSession, table: str, start: datetime
) -> dict[str, list[dict[str, Any]]]:
    sql = text(
        f"""
        SELECT provider AS owner, coalesce(failure_code, 'unknown') AS code, count(*) AS n,
               max(recorded_at) AS last
        FROM sourcing.{table}
        WHERE recorded_at >= :start AND outcome IN ('failed', 'partial')
        GROUP BY 1, 2 ORDER BY 3 DESC
        """
    )
    return _by_owner((await db.execute(sql, {"start": start})).mappings())


def _by_owner(rows: Any) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row["owner"], []).append({k: v for k, v in row.items() if k != "owner"})
    return grouped


async def recent_runs(db: AsyncSession, table: str, limit: int) -> list[dict[str, Any]]:
    domain = "domain" if table in _WITH_DOMAIN else "NULL::text AS domain"
    caller = "NULL::text AS caller_service" if table in _WITHOUT_CALLER else "caller_service"
    sql = text(
        f"""
        SELECT id, {domain}, {caller}, status, attempt, error_code,
               created_at, started_at, completed_at
        FROM sourcing.{table} ORDER BY created_at DESC LIMIT :limit
        """
    )
    return [dict(r) for r in (await db.execute(sql, {"limit": limit})).mappings()]


async def intake(db: AsyncSession, table: str, column: str, where: str) -> dict[str, Any]:
    sql = text(
        f"""
        SELECT count(*) AS rows, max({column}) AS last_at,
          count(*) FILTER (WHERE {column} >= now() - interval '1 day') AS last_day
        FROM sourcing.{table} WHERE {where}
        """
    )
    return dict((await db.execute(sql)).mappings().one())


async def registers(db: AsyncSession) -> list[dict[str, Any]]:
    sql = text(
        """
        SELECT source, count(*) AS rows, max(discovered_at) AS last_at,
          count(*) FILTER (WHERE NOT processed) AS unprocessed,
          count(*) FILTER (WHERE domain IS NOT NULL) AS with_domain
        FROM sourcing.register_discoveries GROUP BY source ORDER BY source
        """
    )
    return [dict(r) for r in (await db.execute(sql)).mappings()]


async def investor_reads(db: AsyncSession) -> dict[str, Any]:
    sql = text(
        """
        SELECT count(*) AS investors, max(last_read_at) AS last_at,
          count(*) FILTER (WHERE last_outcome <> 'complete') AS not_ok
        FROM sourcing.investor_reads
        """
    )
    return dict((await db.execute(sql)).mappings().one())


async def hn_threads(db: AsyncSession) -> list[dict[str, Any]]:
    sql = text(
        """
        SELECT thread_id, month, last_poll_kind, last_poll_started_at, last_poll_outcome,
               last_failure_code, final_pass_at
        FROM sourcing.hn_hiring_threads ORDER BY month DESC LIMIT 3
        """
    )
    return [dict(r) for r in (await db.execute(sql)).mappings()]


async def quotas(db: AsyncSession) -> list[dict[str, Any]]:
    sql = text(
        """
        SELECT source, period, period_start, used, updated_at FROM sourcing.api_quota_usage
        WHERE period_start >= current_date - 31 ORDER BY updated_at DESC LIMIT 60
        """
    )
    return [dict(r) for r in (await db.execute(sql)).mappings()]


async def directory(db: AsyncSession, domains: list[str]) -> list[dict[str, Any]]:
    sql = text(
        """
        SELECT d.domain,
          coalesce(array_agg(DISTINCT r.company_name) FILTER (WHERE r.company_name IS NOT NULL),
                   '{}') AS names,
          coalesce(array_agg(DISTINCT r.source) FILTER (WHERE r.source IS NOT NULL), '{}')
            AS sources,
          (array_agg(r.country ORDER BY r.discovered_at DESC))[1] AS country,
          EXISTS (SELECT 1 FROM sourcing.domain_job_boards b
                  JOIN sourcing.job_postings p ON p.board_id = b.board_id AND p.status = 'open'
                  WHERE b.domain = d.domain) AS hiring
        FROM unnest(CAST(:domains AS text[])) AS d(domain)
        LEFT JOIN sourcing.register_discoveries r ON r.domain = d.domain
        GROUP BY d.domain
        """
    )
    return [dict(r) for r in (await db.execute(sql, {"domains": domains})).mappings()]


async def company_extras(db: AsyncSession, domain: str) -> dict[str, Any]:
    """Freshness and history of everything sourcing holds for one domain."""
    params = {"d": domain}
    parts = {
        "register_leads": ("register_discoveries", "discovered_at"),
        "job_boards": ("domain_job_boards", "last_discovered_at"),
        "funding_rounds": ("funding_rounds", "created_at"),
        "portfolio_entries": ("portfolio_entries", "last_seen_at"),
        "signals": ("company_signals", "last_observed_at"),
        "pages_read": ("web_pages", "read_at"),
        "people_runs": ("people_runs", "created_at"),
        "signal_runs": ("signal_runs", "created_at"),
    }
    sources = []
    for key, (table, column) in parts.items():
        count = text(
            f"SELECT count(*) AS n, max({column}) AS last_at "
            f"FROM sourcing.{table} WHERE domain = :d"
        )
        row = (await db.execute(count, params)).mappings().one()
        sources.append({"key": key, "rows": int(row["n"]), "last_at": row["last_at"]})
    research = text(
        """
        SELECT id, status, attempt, error_code, caller_service, created_at, completed_at
        FROM sourcing.research_runs WHERE domain = :d ORDER BY created_at DESC LIMIT 20
        """
    )
    # Postings and scans are counted apart: joined together, each scan of a
    # board would count all its postings again.
    postings = text(
        """
        WITH boards AS (SELECT board_id FROM sourcing.domain_job_boards WHERE domain = :d),
        jobs AS (
          SELECT count(*) FILTER (WHERE status = 'open') AS open,
                 count(*) FILTER (WHERE status <> 'open') AS closed,
                 max(last_seen_at) AS last_seen
          FROM sourcing.job_postings WHERE board_id IN (SELECT board_id FROM boards)
        ),
        scans AS (
          SELECT max(completed_at) AS last_scan,
                 (array_agg(outcome ORDER BY observed_at DESC))[1] AS last_scan_outcome
          FROM sourcing.job_board_scans WHERE board_id IN (SELECT board_id FROM boards)
        )
        SELECT * FROM jobs CROSS JOIN scans
        """
    )
    other_domains = text(
        """
        SELECT DISTINCT r2.domain FROM sourcing.register_discoveries r1
        JOIN sourcing.register_discoveries r2
          ON lower(r2.company_name) = lower(r1.company_name) AND r2.domain <> r1.domain
        WHERE r1.domain = :d AND r2.domain IS NOT NULL LIMIT 10
        """
    )
    evidence = text(
        """
        SELECT signal_type, title, claim_source, evidence_check, lifecycle_status,
               first_observed_at, last_observed_at
        FROM sourcing.company_signals WHERE domain = :d ORDER BY last_observed_at DESC LIMIT 20
        """
    )
    return {
        "sources": sources,
        "research_runs": [dict(r) for r in (await db.execute(research, params)).mappings()],
        "postings": dict((await db.execute(postings, params)).mappings().one()),
        "conflicting_domains": [r[0] for r in (await db.execute(other_domains, params)).all()],
        "evidence": [dict(r) for r in (await db.execute(evidence, params)).mappings()],
    }
