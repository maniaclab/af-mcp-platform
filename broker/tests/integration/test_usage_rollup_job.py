"""``af-mcp-broker usage rollup`` (issue #663) against a real ephemeral Postgres: one retention pass with the broker's settings, and the exit code the CronJob reports.

The usage tables are shared by every test in this session's database, so
each test here empties them first.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest
import structlog.testing
from usage_postgres_support import _record

from af_mcp_broker.config import Settings
from af_mcp_broker.usage import postgres as usage_postgres
from af_mcp_broker.usage.postgres import PostgresUsageStore
from af_mcp_broker.usage.rollup import run_usage_rollup

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_TABLES = "af_mcp_usage_events, af_mcp_usage_daily, af_mcp_usage_daily_content"


def _days_ago(days: int) -> float:
    return (datetime.now(tz=UTC) - timedelta(days=days)).timestamp()


async def _count(dsn: str, table: str) -> int:
    conn = await asyncpg.connect(dsn)
    try:
        return int(await conn.fetchval(f"SELECT count(*) FROM {table}"))
    finally:
        await conn.close()


@pytest.fixture
async def seeded(postgres_dsn: str, postgres_pool: asyncpg.Pool) -> AsyncIterator[str]:
    """Empty usage tables holding one row past a 90-day retention and one inside it."""
    store = PostgresUsageStore(postgres_pool)
    await store.start()
    conn = await asyncpg.connect(postgres_dsn)
    try:
        await conn.execute(f"TRUNCATE {_TABLES} CASCADE")
    finally:
        await conn.close()
    await store.record_many(
        [
            _record(audit_id="old", timestamp=_days_ago(100)),
            _record(audit_id="new", timestamp=_days_ago(1)),
        ]
    )
    return postgres_dsn


def _settings(dsn: str, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "usage_store_backend": "postgres",
        "postgres_dsn": dsn,
        "usage_retention_days": 90,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


async def test_a_pass_folds_rows_past_retention_and_exits_zero(seeded: str) -> None:
    with structlog.testing.capture_logs() as logs:
        assert await run_usage_rollup(_settings(seeded)) == 0

    assert await _count(seeded, "af_mcp_usage_events") == 1
    assert await _count(seeded, "af_mcp_usage_daily") == 1
    [completed] = [e for e in logs if e["event"] == "usage.rollup_completed"]
    assert completed["retention_days"] == 90


async def test_a_pass_opens_one_pool_of_the_configured_size_and_closes_it(
    seeded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #670: the job pod holds at most POSTGRES_POOL_MAX_SIZE connections, like a replica."""
    pools: list[asyncpg.Pool] = []
    real_create_pool = asyncpg.create_pool

    def _create_pool(*args: Any, **kwargs: Any) -> asyncpg.Pool:
        pools.append(real_create_pool(*args, **kwargs))
        return pools[-1]

    monkeypatch.setattr(asyncpg, "create_pool", _create_pool)

    assert await run_usage_rollup(_settings(seeded, postgres_pool_max_size=2)) == 0

    (pool,) = pools
    assert pool.get_max_size() == 2
    assert pool.is_closing()


async def test_a_pass_while_another_run_holds_the_lock_is_skipped(
    seeded: str,
) -> None:
    holder = await asyncpg.connect(seeded)
    try:
        await holder.execute(
            "SELECT pg_advisory_lock($1)", usage_postgres._ROLLUP_LOCK_KEY
        )
        with structlog.testing.capture_logs() as logs:
            assert await run_usage_rollup(_settings(seeded)) == 0
        await holder.execute(
            "SELECT pg_advisory_unlock($1)", usage_postgres._ROLLUP_LOCK_KEY
        )
    finally:
        await holder.close()

    assert await _count(seeded, "af_mcp_usage_events") == 2
    [skipped] = [e for e in logs if e["event"] == "usage.rollup_skipped"]
    assert skipped["reason"] == "locked"
    assert skipped["log_level"] == "info"


async def test_the_in_memory_usage_store_is_refused() -> None:
    with structlog.testing.capture_logs() as logs:
        assert await run_usage_rollup(Settings(_env_file=None)) == 2

    [refused] = [e for e in logs if e["event"] == "usage.rollup_refused"]
    assert refused["reason"] == "usage_store_not_postgres"
    assert refused["log_level"] == "error"


async def test_retention_off_is_refused(seeded: str) -> None:
    with structlog.testing.capture_logs() as logs:
        assert await run_usage_rollup(_settings(seeded, usage_retention_days=0)) == 2

    assert await _count(seeded, "af_mcp_usage_events") == 2
    [refused] = [e for e in logs if e["event"] == "usage.rollup_refused"]
    assert refused["reason"] == "retention_disabled"


async def test_an_unreachable_database_fails_the_run() -> None:
    # Nothing listens on port 1.
    broken = _settings("postgresql://nobody@127.0.0.1:1/none")

    with structlog.testing.capture_logs() as logs:
        assert await run_usage_rollup(broken) == 1

    [failed] = [e for e in logs if e["event"] == "usage.rollup_failed"]
    assert failed["log_level"] == "error"
    assert failed["exc_info"] is True
