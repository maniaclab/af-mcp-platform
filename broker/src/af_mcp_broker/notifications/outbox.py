"""The notification outbox (issue #587): one row per message per channel, written in the notifying feature's own transaction.

A feature calls ``enqueue`` on the connection that stores its own change, so
a message exists exactly when that change was committed: a failed insert
sends nothing, and a crash after the commit still sends. The table lives in
the platform database (POSTGRES_DSN), beside every notifying feature's own
tables; ``PostgresNotificationStore`` (notifications/store.py) creates it,
and ``PostgresOutbox`` is the worker's view of it.

Every replica runs a worker. ``claim_due`` takes due rows with ``FOR UPDATE
SKIP LOCKED`` and pushes their ``next_attempt_at`` past a lease in the same
statement, so two replicas never send one message at the same time, and a
replica that dies mid-send leaves the row to be retried when the lease ends.
Delivery is therefore at least once.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from af_mcp_broker.errors import require

if TYPE_CHECKING:
    from collections.abc import Sequence

    import asyncpg
    from asyncpg.pool import PoolConnectionProxy

    from af_mcp_broker.notifications.formatting import Block

OUTBOX_DDL = """
CREATE TABLE IF NOT EXISTS af_mcp_notification_outbox (
    id bigserial PRIMARY KEY,
    channel text NOT NULL,
    source text NOT NULL,
    text text NOT NULL,
    -- Slack Block Kit blocks; NULL for a type without them, which posts its
    -- text only.
    blocks jsonb,
    -- A mail's subject and HTML part (mailgun); NULL for a chat message. A
    -- mail's plain text body is "text".
    subject text,
    html text,
    created_at double precision NOT NULL,
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at double precision NOT NULL,
    delivered_at double precision,
    abandoned_at double precision,
    last_error text
);
CREATE INDEX IF NOT EXISTS af_mcp_notification_outbox_due
    ON af_mcp_notification_outbox (next_attempt_at)
    WHERE delivered_at IS NULL AND abandoned_at IS NULL;
"""


@dataclass(frozen=True)
class OutboxMessage:
    """One message to enqueue: the rendered *text* for *channel*, *blocks* for a type that has them, and *subject* and *html* for a mail; *source* names the event, for logs."""

    channel: str
    source: str
    text: str
    blocks: list[Block] | None = None
    subject: str | None = None
    html: str | None = None


@dataclass(frozen=True)
class PendingMessage:
    """A claimed message; *attempts* counts the earlier failed sends."""

    message_id: int
    channel: str
    source: str
    text: str
    blocks: list[Block] | None
    subject: str | None
    html: str | None
    attempts: int


@dataclass(frozen=True)
class OutboxCounts:
    """Messages delivered and abandoned since a moment, and those still waiting to be sent."""

    delivered: int
    abandoned: int
    pending: int


async def enqueue(
    conn: asyncpg.Connection | PoolConnectionProxy[asyncpg.Record],
    messages: Sequence[OutboxMessage],
) -> None:
    """Add *messages* on *conn*, inside the caller's transaction."""
    now = time.time()
    await conn.executemany(
        "INSERT INTO af_mcp_notification_outbox "
        "(channel, source, text, blocks, subject, html, created_at, "
        "next_attempt_at) "
        "VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7, $7)",
        [
            (
                m.channel,
                m.source,
                m.text,
                None if m.blocks is None else json.dumps(m.blocks),
                m.subject,
                m.html,
                now,
            )
            for m in messages
        ],
    )


class PostgresOutbox:
    """The worker's operations on the outbox table, over the notification store's pool."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def enqueue(self, messages: Sequence[OutboxMessage]) -> None:
        """Add *messages* in a transaction of their own, for a sender with no change of its own to commit them with."""
        async with self._pool.acquire() as conn, conn.transaction():
            await enqueue(conn, messages)

    async def enqueue_once(
        self, messages: Sequence[OutboxMessage]
    ) -> list[OutboxMessage]:
        """Add each of *messages* unless the outbox already holds a message with its ``source`` and ``channel``; return those added.

        A scheduled sender names its run in ``source`` (the daily report's
        is ``report.daily:<date>``), so running it again for the same run
        adds nothing. The outbox keeps every row, delivered or abandoned, so
        the check holds however long ago the first run was. A transaction
        advisory lock per (source, channel), taken in the order of
        *messages*, makes two concurrent runs check one after the other.
        """
        added: list[OutboxMessage] = []
        async with self._pool.acquire() as conn, conn.transaction():
            for message in messages:
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                    f"af_mcp_notification_outbox:{message.source}:{message.channel}",
                )
                if not await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM af_mcp_notification_outbox "
                    "WHERE source = $1 AND channel = $2)",
                    message.source,
                    message.channel,
                ):
                    added.append(message)
            if added:
                await enqueue(conn, added)
        return added

    async def counts_since(self, since: float) -> OutboxCounts:
        """Return the messages delivered and abandoned at or after *since*, and those still waiting."""
        row = require(
            await self._pool.fetchrow(
                "SELECT count(*) FILTER (WHERE delivered_at >= $1) AS delivered, "
                "count(*) FILTER (WHERE abandoned_at >= $1) AS abandoned, "
                "count(*) FILTER (WHERE delivered_at IS NULL "
                "AND abandoned_at IS NULL) AS pending "
                "FROM af_mcp_notification_outbox",
                since,
            ),
            "an aggregate query returns one row",
        )
        return OutboxCounts(
            delivered=row["delivered"],
            abandoned=row["abandoned"],
            pending=row["pending"],
        )

    async def claim_due(self, limit: int, lease_seconds: float) -> list[PendingMessage]:
        """Return up to *limit* due messages, leased to this caller for *lease_seconds*."""
        now = time.time()
        rows = await self._pool.fetch(
            """
            UPDATE af_mcp_notification_outbox
            SET next_attempt_at = $2
            WHERE id IN (
                SELECT id FROM af_mcp_notification_outbox
                WHERE delivered_at IS NULL AND abandoned_at IS NULL
                  AND next_attempt_at <= $1
                ORDER BY next_attempt_at
                LIMIT $3
                FOR UPDATE SKIP LOCKED
            )
            RETURNING id, channel, source, text, blocks, subject, html, attempts
            """,
            now,
            now + lease_seconds,
            limit,
        )
        return [
            PendingMessage(
                message_id=row["id"],
                channel=row["channel"],
                source=row["source"],
                text=row["text"],
                # asyncpg returns jsonb as its JSON text.
                blocks=None if row["blocks"] is None else json.loads(row["blocks"]),
                subject=row["subject"],
                html=row["html"],
                attempts=row["attempts"],
            )
            for row in rows
        ]

    async def mark_delivered(self, message_id: int) -> None:
        """Record that *message_id* was accepted by its channel."""
        await self._pool.execute(
            "UPDATE af_mcp_notification_outbox SET delivered_at = $2 WHERE id = $1",
            message_id,
            time.time(),
        )

    async def mark_failed(
        self, message_id: int, *, error: str, retry_at: float | None
    ) -> None:
        """Record a failed send; retry at *retry_at*, or abandon the message when it is None."""
        if retry_at is None:
            await self._pool.execute(
                "UPDATE af_mcp_notification_outbox "
                "SET attempts = attempts + 1, last_error = $2, abandoned_at = $3 "
                "WHERE id = $1",
                message_id,
                error,
                time.time(),
            )
            return
        await self._pool.execute(
            "UPDATE af_mcp_notification_outbox "
            "SET attempts = attempts + 1, last_error = $2, next_attempt_at = $3 "
            "WHERE id = $1",
            message_id,
            error,
            retry_at,
        )
