"""The process's one connection pool to the platform database (issue #670).

Every feature that keeps state in Postgres -- the usage store, the
maintenance-mode store, the feedback inbox and the notification outbox --
reads and writes the same database (``POSTGRES_DSN``) through this one pool,
so a broker replica or a job pod holds at most ``POSTGRES_POOL_MAX_SIZE``
connections to it. The stores take the pool and only create their own
tables; whoever opens the pool (the app lifespan, a CronJob command) closes
it after every store that uses it.

Sharing is safe because no store keeps state on a connection between
acquisitions: the advisory locks are transaction-scoped
(``pg_try_advisory_xact_lock`` in the usage rollup, ``pg_advisory_xact_lock``
in the outbox's ``enqueue_once``) and nothing sets session variables.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import asyncpg

from af_mcp_broker.constants import POOL_MIN_SIZE

if TYPE_CHECKING:
    from contextlib import AsyncExitStack

    from af_mcp_broker.config import Settings


async def open_pool(settings: Settings, stack: AsyncExitStack) -> asyncpg.Pool | None:
    """Open the pool to the platform database and register its close on *stack*; None when no feature keeps state in Postgres.

    Open it before any store that uses it: *stack* closes in reverse order,
    so the pool then closes after them.
    """
    config = settings.postgres
    if config is None:
        return None
    return await stack.enter_async_context(
        asyncpg.create_pool(
            config.dsn.get_secret_value(),
            min_size=POOL_MIN_SIZE,
            max_size=config.pool_max_size,
        )
    )
