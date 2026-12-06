"""The notification outbox's owner (issue #666): creates the outbox table in the platform database and serves it to the worker and to senders with no change of their own.

Notifications are platform infrastructure; the feedback inbox and the daily
report are two of their senders. A sender that commits a change of its own
with its messages (the feedback inbox) writes them with
``notifications.outbox.enqueue`` on its own connection to the same database,
inside its own transaction, so it needs this store only to have created the
table.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from af_mcp_broker.notifications.outbox import OUTBOX_DDL, PostgresOutbox

if TYPE_CHECKING:
    import asyncpg


class PostgresNotificationStore:
    """The notification outbox in Postgres, on the process's shared asyncpg *pool* (postgres.py), which its opener closes."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def start(self) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(OUTBOX_DDL)

    def outbox(self) -> PostgresOutbox:
        """Return the outbox, for the delivery worker and for a sender that enqueues in a transaction of its own."""
        return PostgresOutbox(self._pool)
