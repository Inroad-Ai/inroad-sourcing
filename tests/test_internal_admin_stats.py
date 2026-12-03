from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

from app.services import internal_admin


class _Rows:
    def __init__(self, values: list[tuple]) -> None:
        self._values = values

    def __iter__(self):
        return iter(self._values)


class _DB:
    def __init__(self, *results: _Rows) -> None:
        self._results = iter(results)

    async def execute(self, _statement):
        return next(self._results)


async def test_stats_combines_research_and_discovery_olostep_usage(monkeypatch):
    monkeypatch.setattr(
        internal_admin.admin_reads,
        "run_counts",
        AsyncMock(return_value={"research": {"completed": 1}}),
    )
    monkeypatch.setattr(
        internal_admin.admin_reads,
        "paused_source_count",
        AsyncMock(return_value=2),
    )
    research_at = datetime(2026, 11, 12, 8, tzinfo=UTC)
    discovery_at = datetime(2026, 11, 13, 9, tzinfo=UTC)
    db = _DB(
        _Rows(
            [
                (
                    research_at,
                    {"stats": {"llm_calls": 2, "input_tokens": 30, "output_tokens": 8}},
                    {
                        "augmentation": {
                            "provider": "olostep",
                            "max_calls": 4,
                            "calls": 3,
                            "searches": 1,
                            "scrapes": 2,
                            "cache_hits": 1,
                            "failures": 1,
                            "documents_added": 2,
                            "documents_replaced": 1,
                            "duplicates_skipped": 3,
                            "gaps": ["careers", "about"],
                            "refused": ["budget"],
                        }
                    },
                )
            ]
        ),
        _Rows(
            [
                (
                    discovery_at,
                    {
                        "usage": {
                            "provider": "olostep",
                            "max_calls": 8,
                            "calls": 5,
                            "query_searches": 3,
                            "resolution_searches": 2,
                            "cache_hits": 2,
                            "failures": 0,
                        }
                    },
                )
            ]
        ),
    )

    result = await internal_admin.stats(
        db,
        start_at=datetime(2026, 11, 11, 12, tzinfo=UTC),
        end_at=datetime(2026, 11, 14, 12, tzinfo=UTC),
    )

    assert result.olostep_requests == 8
    assert result.cache_hit_rate == 3 / 11
    assert result.extraction_llm_calls == 2
    assert result.olostep.totals.model_dump() == {
        "runs": 2,
        "budgeted_requests": 12,
        "requests": 8,
        "cache_hits": 3,
        "cache_hit_rate": 3 / 11,
        "failures": 1,
        "searches": 1,
        "scrapes": 2,
        "query_searches": 3,
        "resolution_searches": 2,
        "documents_added": 2,
        "documents_replaced": 1,
        "duplicates_skipped": 3,
        "gaps_identified": 2,
        "refused_actions": 1,
    }
    assert [row.requests for row in result.olostep.by_workload] == [3, 5]
    assert len(result.olostep.daily) == 4
    assert result.olostep.daily[1].research_requests == 3
    assert result.olostep.daily[2].discovery_requests == 5


async def test_stats_ignores_non_olostep_payloads(monkeypatch):
    monkeypatch.setattr(internal_admin.admin_reads, "run_counts", AsyncMock(return_value={}))
    monkeypatch.setattr(
        internal_admin.admin_reads, "paused_source_count", AsyncMock(return_value=0)
    )
    db = _DB(
        _Rows(
            [
                (
                    datetime(2026, 11, 14, tzinfo=UTC),
                    None,
                    {"augmentation": {"provider": "other", "calls": 99}},
                )
            ]
        ),
        _Rows([]),
    )

    result = await internal_admin.stats(
        db,
        start_at=datetime(2026, 11, 14, tzinfo=UTC),
        end_at=datetime(2026, 11, 15, tzinfo=UTC),
    )

    assert result.olostep.totals.requests == 0
    assert result.olostep.totals.cache_hit_rate == 0
