"""The notification outbox and its worker (issue #587) against a real ephemeral Postgres; the webhooks are an httpx2 MockTransport.

The outbox table is shared by every test in this session's database, so each
test here empties it first.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import asyncpg
import httpx2
import pytest
import structlog.testing

from af_mcp_broker.config import NotificationChannelConfig
from af_mcp_broker.notifications import Notice, render_blocks
from af_mcp_broker.notifications.delivery import (
    MAX_ATTEMPTS,
    NotificationWorker,
    Notifier,
    retry_delay_seconds,
)
from af_mcp_broker.notifications.outbox import (
    OUTBOX_DDL,
    OutboxMessage,
    PostgresOutbox,
    enqueue,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_SLACK_URL = "https://hooks.slack.example/services/T0/B0/secret-part"
_MATTERMOST_URL = "https://chat.example.org/hooks/secret-part"


@pytest.fixture
async def pool(postgres_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    pool = await asyncpg.create_pool(postgres_dsn, min_size=1, max_size=2)
    async with pool.acquire() as conn:
        await conn.execute(OUTBOX_DDL)
        await conn.execute("TRUNCATE af_mcp_notification_outbox")
    yield pool
    await pool.close()


@pytest.fixture
def channels(monkeypatch: pytest.MonkeyPatch) -> dict[str, NotificationChannelConfig]:
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_OPS", _SLACK_URL)
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_CERN", _MATTERMOST_URL)
    return {
        "ops": NotificationChannelConfig(name="ops", type="slack"),
        "cern": NotificationChannelConfig(name="cern", type="mattermost"),
    }


class _Webhooks:
    """Records every POST and answers with *status* (or raises *error*)."""

    def __init__(self, status: int = 200, error: Exception | None = None) -> None:
        self.status = status
        self.error = error
        self.posts: list[tuple[str, Any]] = []

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        if self.error is not None:
            raise self.error
        self.posts.append((str(request.url), request.read()))
        return httpx2.Response(self.status)


def _worker(
    pool: asyncpg.Pool, channels: dict[str, NotificationChannelConfig], hooks: _Webhooks
) -> NotificationWorker:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(hooks.handle))
    return NotificationWorker(PostgresOutbox(pool), channels, client)


async def _rows(pool: asyncpg.Pool) -> list[asyncpg.Record]:
    return await pool.fetch(
        "SELECT channel, attempts, delivered_at, abandoned_at, last_error, "
        "next_attempt_at FROM af_mcp_notification_outbox ORDER BY id"
    )


async def _enqueue(pool: asyncpg.Pool, *messages: OutboxMessage) -> None:
    async with pool.acquire() as conn, conn.transaction():
        await enqueue(conn, messages)


_MESSAGE = OutboxMessage(channel="ops", source="feedback.submitted", text="hello")


# ---------------------------------------------------------------------------
# Notifier
# ---------------------------------------------------------------------------


def test_the_notifier_renders_once_per_channel_for_its_type(channels) -> None:
    notice = Notice(title="New", fields=(("Category", "a_b"),), quote=None, link=None)

    messages = Notifier(channels).messages(
        ["ops", "cern"], notice, source="feedback.submitted"
    )

    assert [(m.channel, m.text) for m in messages] == [
        ("ops", "*New*\n*Category:* a_b"),
        ("cern", "**New**\n**Category:** a\\_b"),
    ]
    assert messages[0].blocks == render_blocks("slack", notice)
    assert messages[1].blocks is None


# ---------------------------------------------------------------------------
# The outbox is transactional
# ---------------------------------------------------------------------------


async def test_a_rolled_back_transaction_enqueues_nothing(pool) -> None:
    class _Abort(Exception):
        pass

    async def _enqueue_then_abort() -> None:
        async with pool.acquire() as conn, conn.transaction():
            await enqueue(conn, [_MESSAGE])
            raise _Abort

    with pytest.raises(_Abort):
        await _enqueue_then_abort()

    assert await _rows(pool) == []


async def test_a_claimed_message_is_leased_to_one_claimant(pool) -> None:
    await _enqueue(pool, _MESSAGE)
    outbox = PostgresOutbox(pool)

    first = await outbox.claim_due(10, lease_seconds=60)
    second = await outbox.claim_due(10, lease_seconds=60)

    assert [m.text for m in first] == ["hello"]
    assert second == []


# ---------------------------------------------------------------------------
# The worker
# ---------------------------------------------------------------------------


async def test_the_worker_posts_text_to_the_webhook_and_marks_it_delivered(
    pool, channels
) -> None:
    hooks = _Webhooks()
    await _enqueue(pool, _MESSAGE)

    assert await _worker(pool, channels, hooks).run_once() == 1

    assert hooks.posts == [(_SLACK_URL, b'{"text":"hello"}')]
    [row] = await _rows(pool)
    assert row["delivered_at"] is not None
    assert row["attempts"] == 0


_BLOCKS = [{"type": "header", "text": {"type": "plain_text", "text": "hello"}}]


async def test_blocks_survive_the_outbox(pool) -> None:
    await _enqueue(pool, replace(_MESSAGE, blocks=_BLOCKS))

    [claimed] = await PostgresOutbox(pool).claim_due(10, lease_seconds=60)

    assert claimed.blocks == _BLOCKS


async def test_the_worker_posts_blocks_beside_the_fallback_text(pool, channels) -> None:
    hooks = _Webhooks()
    await _enqueue(pool, replace(_MESSAGE, blocks=_BLOCKS))

    await _worker(pool, channels, hooks).run_once()

    [(url, body)] = hooks.posts
    assert url == _SLACK_URL
    assert json.loads(body) == {"text": "hello", "blocks": _BLOCKS}


async def test_the_ddl_adds_the_blocks_column_to_an_existing_outbox(pool) -> None:
    """A table without the blocks column gains it; its rows post text only."""
    async with pool.acquire() as conn:
        await conn.execute("ALTER TABLE af_mcp_notification_outbox DROP COLUMN blocks")
        await conn.execute(OUTBOX_DDL)
    await _enqueue(pool, _MESSAGE)

    [claimed] = await PostgresOutbox(pool).claim_due(10, lease_seconds=60)

    assert claimed.blocks is None


async def test_a_failed_send_is_retried_later_and_logged_without_the_url(
    pool, channels
) -> None:
    hooks = _Webhooks(status=500)
    await _enqueue(pool, _MESSAGE)

    with structlog.testing.capture_logs() as logs:
        await _worker(pool, channels, hooks).run_once()

    [row] = await _rows(pool)
    assert row["delivered_at"] is None
    assert row["abandoned_at"] is None
    assert row["attempts"] == 1
    assert row["last_error"] == "upstream_status 500"
    [entry] = [e for e in logs if e["event"] == "notifications.delivery_failed"]
    assert entry["upstream_status"] == 500
    assert entry["channel"] == "ops"
    assert "secret-part" not in repr(logs)


async def test_a_transport_error_is_recorded_by_its_type(pool, channels) -> None:
    hooks = _Webhooks(error=httpx2.ConnectError(f"cannot reach {_SLACK_URL}"))
    await _enqueue(pool, _MESSAGE)

    with structlog.testing.capture_logs() as logs:
        await _worker(pool, channels, hooks).run_once()

    [row] = await _rows(pool)
    assert row["last_error"] == "ConnectError"
    assert "secret-part" not in repr(logs)


async def test_a_message_is_abandoned_after_max_attempts(pool, channels) -> None:
    hooks = _Webhooks(status=500)
    await _enqueue(pool, _MESSAGE)
    await pool.execute(
        "UPDATE af_mcp_notification_outbox SET attempts = $1", MAX_ATTEMPTS - 1
    )

    with structlog.testing.capture_logs() as logs:
        await _worker(pool, channels, hooks).run_once()

    [row] = await _rows(pool)
    assert row["abandoned_at"] is not None
    assert row["attempts"] == MAX_ATTEMPTS
    assert any(e["event"] == "notifications.delivery_abandoned" for e in logs)


async def test_a_message_for_a_removed_channel_is_abandoned(pool, channels) -> None:
    hooks = _Webhooks()
    await _enqueue(pool, OutboxMessage(channel="gone", source="s", text="t"))

    await _worker(pool, channels, hooks).run_once()

    [row] = await _rows(pool)
    assert row["abandoned_at"] is not None
    assert row["last_error"] == "channel_not_configured"
    assert hooks.posts == []


@pytest.mark.parametrize(
    ("attempts", "expected"), [(1, 30.0), (2, 60.0), (3, 120.0), (8, 3600.0)]
)
def test_retries_back_off_exponentially_to_an_hour(
    attempts: int, expected: float
) -> None:
    assert retry_delay_seconds(attempts) == expected


async def test_a_started_worker_delivers_until_stopped(pool, channels) -> None:
    hooks = _Webhooks()
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(hooks.handle))
    worker = NotificationWorker(
        PostgresOutbox(pool), channels, client, poll_interval_seconds=0.01
    )
    worker.start()
    try:
        await _enqueue(pool, _MESSAGE)
        async with asyncio.timeout(5):
            while not hooks.posts:
                await asyncio.sleep(0.01)
    finally:
        await worker.stop()

    assert hooks.posts == [(_SLACK_URL, b'{"text":"hello"}')]
