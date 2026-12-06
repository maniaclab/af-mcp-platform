"""The notification outbox's owner (issue #666): creates the outbox table in the platform database and serves it to the worker and to senders with no change of their own.

Notifications are platform infrastructure; the feedback inbox and the daily
report are two of their senders. A sender that commits a change of its own
with its messages (the feedback inbox) writes them with
``notifications.outbox.enqueue`` on its own connection to the same database,
inside its own transaction, so it needs this store only to have created the
table.
"""

from __future__ import annotations

import asyncpg

from af_mcp_broker.constants import POOL_MAX_SIZE, POOL_MIN_SIZE
from af_mcp_broker.notifications.outbox import OUTBOX_DDL, PostgresOutbox


class PostgresNotificationStore:
    """The notification outbox in Postgres (asyncpg), over a pool of its own."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None

    async def start(self) -> None:
        self._pool = await asyncpg.create_pool(
            self._dsn, min_size=POOL_MIN_SIZE, max_size=POOL_MAX_SIZE
        )
        async with self._pool.acquire() as conn:
            await conn.execute(OUTBOX_DDL)

    async def aclose(self) -> None:
        if self._pool is None:
            return
        await self._pool.close()
        self._pool = None

    def outbox(self) -> PostgresOutbox:
        """Return the outbox, for the delivery worker and for a sender that enqueues in a transaction of its own."""
        if self._pool is None:
            raise RuntimeError("PostgresNotificationStore used before start()")
        return PostgresOutbox(self._pool)
