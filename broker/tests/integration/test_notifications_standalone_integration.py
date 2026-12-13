"""The notification outbox stands on its own (issue #666): with FEEDBACK_ENABLED false, the lifespan's start_notifications creates the outbox in the platform database and its worker delivers what a sender enqueues, against a real ephemeral Postgres and webhooks answered by an httpx2 MockTransport."""

from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from typing import Any

import asyncpg
import httpx2
import pytest

from af_mcp_broker.config import Settings
from af_mcp_broker.notifications.outbox import OutboxMessage
from af_mcp_broker.postgres import open_pool
from af_mcp_broker.wiring.lifecycle import start_notifications

_SLACK_URL = "https://hooks.slack.example/services/T0/B0/secret-part"


@pytest.fixture
async def no_outbox(postgres_dsn: str) -> None:
    """Drop the session database's outbox, so a test sees who creates it."""
    conn = await asyncpg.connect(postgres_dsn)
    try:
        await conn.execute("DROP TABLE IF EXISTS af_mcp_notification_outbox")
    finally:
        await conn.close()


async def _outbox_exists(dsn: str) -> bool:
    conn = await asyncpg.connect(dsn)
    try:
        return bool(
            await conn.fetchval(
                "SELECT to_regclass('af_mcp_notification_outbox') IS NOT NULL"
            )
        )
    finally:
        await conn.close()


class TestNotificationsWithoutTheFeedbackInbox:
    """Channels and the platform database are enough; the feedback inbox stays off."""

    @pytest.fixture
    def settings(self, monkeypatch: pytest.MonkeyPatch, postgres_dsn: str) -> Settings:
        monkeypatch.setenv("POSTGRES_DSN", postgres_dsn)
        monkeypatch.setenv(
            "NOTIFICATION_CHANNELS", json.dumps([{"name": "ops", "type": "slack"}])
        )
        monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_OPS", _SLACK_URL)
        settings = Settings(_env_file=None)
        assert settings.feedback_enabled is False
        return settings

    async def test_the_worker_delivers_what_a_sender_enqueues(
        self, settings: Settings, postgres_dsn: str, no_outbox: None
    ) -> None:
        posts: list[tuple[str, Any]] = []

        async def _hook(request: httpx2.Request) -> httpx2.Response:
            posts.append((str(request.url), json.loads(await request.aread())))
            # The POST is seen before the worker records the delivery: a slow
            # webhook widens that window, which the test must wait out
            # (issue #727).
            await asyncio.sleep(0.2)
            return httpx2.Response(200)

        # The worker stops (stack) before its HTTP client closes, as in the app.
        async with (
            httpx2.AsyncClient(transport=httpx2.MockTransport(_hook)) as client,
            AsyncExitStack() as stack,
        ):
            notifications = await start_notifications(
                settings,
                await open_pool(settings, stack),
                client,
                stack,
                poll_interval_seconds=0.01,
            )
            assert notifications is not None
            await notifications.outbox().enqueue(
                [OutboxMessage(channel="ops", source="test", text="hello")]
            )
            # Wait for the delivery to be recorded, not only for the POST:
            # leaving the stack stops the worker, and one stopped between the
            # two leaves delivered_at NULL (issue #727).
            conn = await asyncpg.connect(postgres_dsn)
            try:
                async with asyncio.timeout(5):
                    while not await conn.fetchval(
                        "SELECT delivered_at IS NOT NULL "
                        "FROM af_mcp_notification_outbox WHERE source = 'test'"
                    ):
                        await asyncio.sleep(0.01)
            finally:
                await conn.close()

        assert posts == [(_SLACK_URL, {"text": "hello"})]

    async def test_without_channels_nothing_starts(
        self, postgres_dsn: str, no_outbox: None
    ) -> None:
        settings = Settings(_env_file=None, postgres_dsn=postgres_dsn)

        async with httpx2.AsyncClient() as client, AsyncExitStack() as stack:
            pool = await open_pool(settings, stack)
            assert pool is None
            assert await start_notifications(settings, pool, client, stack) is None

        assert await _outbox_exists(postgres_dsn) is False
