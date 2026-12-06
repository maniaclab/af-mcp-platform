"""``af-mcp-broker usage rollup``: one retention pass over the Postgres usage store (issue #663).

Run by the chart's usage-rollup CronJob with the broker's own environment.
It folds the raw usage rows older than ``USAGE_RETENTION_DAYS`` whole UTC
days into the daily rollup and deletes them, in one transaction
(``PostgresUsageStore.rollup_and_prune``), and exits. The pass takes a
Postgres advisory lock, so a run started by hand (``kubectl create job
--from=cronjob/...``) while the scheduled one is still going skips instead
of scanning the same rows twice.

Exit codes: 0 when the pass ran or another run held the lock, 1 when it
failed, 2 when there is nothing to run (the usage store is not Postgres, or
retention is off).
"""

from __future__ import annotations

from contextlib import AsyncExitStack
from typing import TYPE_CHECKING

import structlog

from af_mcp_broker.config import PostgresUsageStoreConfig
from af_mcp_broker.errors import require
from af_mcp_broker.postgres import open_pool
from af_mcp_broker.usage.postgres import PostgresUsageStore

if TYPE_CHECKING:
    from af_mcp_broker.config import Settings

log = structlog.get_logger(__name__)


async def run_usage_rollup(settings: Settings) -> int:
    """Run one retention pass; return the process exit code."""
    if not isinstance(settings.usage_store, PostgresUsageStoreConfig):
        log.error(
            "usage.rollup_refused",
            reason="usage_store_not_postgres",
            detail="USAGE_STORE_BACKEND is not postgres: there are no raw rows to roll up.",
        )
        return 2
    retention_days = settings.usage_retention_days
    if retention_days <= 0:
        log.error(
            "usage.rollup_refused",
            reason="retention_disabled",
            detail="USAGE_RETENTION_DAYS is 0, which keeps raw rows forever.",
        )
        return 2
    try:
        async with AsyncExitStack() as stack:
            pool = require(
                await open_pool(settings, stack),
                "the postgres usage backend opens the platform pool",
            )
            store = PostgresUsageStore(pool)
            await store.start()
            rolled_up = await store.rollup_and_prune(retention_days)
    except Exception:
        log.exception("usage.rollup_failed")
        return 1
    if not rolled_up:
        log.info("usage.rollup_skipped", reason="locked")
    return 0
