"""``postgres.open_pool``, the process's one pool to the platform database (issue #670), against a REAL ephemeral Postgres (conftest ``postgres_dsn``)."""

from __future__ import annotations

from contextlib import AsyncExitStack

from af_mcp_broker.config import Settings
from af_mcp_broker.constants import POOL_MIN_SIZE
from af_mcp_broker.postgres import open_pool


async def test_the_pool_is_bounded_by_the_setting_instead_of_asyncpgs_defaults(
    postgres_dsn: str,
) -> None:
    """asyncpg.create_pool()'s own defaults (min_size=10, max_size=10) eagerly
    open 10 connections per process regardless of load, which exhausted a
    shared instance's max_connections during a rolling restart (2026-09-19
    production incident). The pool opens POOL_MIN_SIZE connections and grows
    to at most POSTGRES_POOL_MAX_SIZE."""
    settings = Settings(
        _env_file=None,
        postgres_dsn=postgres_dsn,
        usage_store_backend="postgres",
        postgres_pool_max_size=3,
    )

    async with AsyncExitStack() as stack:
        pool = await open_pool(settings, stack)
        assert pool is not None
        assert pool.get_min_size() == POOL_MIN_SIZE
        assert pool.get_max_size() == 3
        assert await pool.fetchval("SELECT 1") == 1

    assert pool.is_closing()


async def test_no_pool_is_opened_when_no_feature_keeps_state_in_postgres(
    postgres_dsn: str,
) -> None:
    settings = Settings(_env_file=None, postgres_dsn=postgres_dsn)

    async with AsyncExitStack() as stack:
        assert await open_pool(settings, stack) is None
