"""Render notifications into outbox messages, and deliver the outbox to the channels' webhooks (issue #587).

``Notifier`` is the one entry point a feature uses: it takes channel names and
a ``Notice`` and returns one rendered ``OutboxMessage`` per channel, which the
feature enqueues in its own transaction. ``NotificationWorker`` sends them in
the background, so a slow or failing webhook never fails the request that
caused the notification. Destinations come only from operator configuration
(``NOTIFICATION_CHANNELS``), never from a request.

A webhook URL is a credential: it is never logged, and a failure is recorded
by its HTTP status or exception type only, since an HTTP library's error
text can quote the URL.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING

import httpx2
import structlog

from af_mcp_broker.notifications.formatting import render, render_blocks
from af_mcp_broker.notifications.outbox import OutboxMessage

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from af_mcp_broker.config import NotificationChannelConfig
    from af_mcp_broker.notifications.formatting import Notice
    from af_mcp_broker.notifications.outbox import PendingMessage, PostgresOutbox

logger = structlog.get_logger(__name__)

# How long a claimed message is held for one send: well above the request
# timeout, so a message is retried only after its sender gave up.
_LEASE_SECONDS = 60.0
_SEND_TIMEOUT_SECONDS = 10.0
_BATCH = 20
# A failed send is retried after 30 s, doubling to at most an hour; after
# MAX_ATTEMPTS failures (about two and a half hours in all) it is abandoned.
_FIRST_RETRY_SECONDS = 30.0
_MAX_RETRY_SECONDS = 3600.0
MAX_ATTEMPTS = 8


class Notifier:
    """Render a ``Notice`` once per named channel."""

    def __init__(self, channels: Mapping[str, NotificationChannelConfig]) -> None:
        self._channels = channels

    def messages(
        self, channel_names: Iterable[str], notice: Notice, *, source: str
    ) -> list[OutboxMessage]:
        """Return one message per channel in *channel_names*, rendered for its type; boot validation guarantees every name is defined."""
        return [
            OutboxMessage(
                channel=name,
                source=source,
                text=render(self._channels[name].type, notice),
                blocks=render_blocks(self._channels[name].type, notice),
            )
            for name in channel_names
        ]


def retry_delay_seconds(attempts: int) -> float:
    """Return the wait before the next send after *attempts* failures."""
    return min(_FIRST_RETRY_SECONDS * 2 ** (attempts - 1), _MAX_RETRY_SECONDS)


class NotificationWorker:
    """Deliver due outbox messages to their channels' webhooks, until cancelled."""

    def __init__(
        self,
        outbox: PostgresOutbox,
        channels: Mapping[str, NotificationChannelConfig],
        http_client: httpx2.AsyncClient,
        *,
        poll_interval_seconds: float = 5.0,
    ) -> None:
        self._outbox = outbox
        self._channels = channels
        self._http_client = http_client
        self._poll_interval_seconds = poll_interval_seconds
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Schedule the delivery loop.  Call once at startup."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name="notification-worker")
            logger.info("notifications.worker_started")

    async def stop(self) -> None:
        """Cancel the delivery loop; a message mid-send is retried when its lease ends."""
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            logger.info("notifications.worker_stopped")

    async def run(self) -> None:
        """Deliver forever, polling every *poll_interval_seconds* while idle."""
        while True:
            try:
                sent = await self.run_once()
            except Exception as exc:  # noqa: BLE001 -- one bad pass must not stop delivery
                logger.warning(
                    "notifications.worker_pass_failed",
                    exc_type=type(exc).__name__,
                    error=str(exc),
                )
                sent = 0
            if not sent:
                await asyncio.sleep(self._poll_interval_seconds)

    async def run_once(self) -> int:
        """Claim and send one batch of due messages; return how many were claimed."""
        pending = await self._outbox.claim_due(_BATCH, _LEASE_SECONDS)
        for message in pending:
            await self._deliver(message)
        return len(pending)

    async def _deliver(self, message: PendingMessage) -> None:
        channel = self._channels.get(message.channel)
        if channel is None:
            await self._fail(message, "channel_not_configured")
            return
        # With blocks, Slack shows them and uses "text" for notifications.
        body: dict[str, object] = {"text": message.text}
        if message.blocks is not None:
            body["blocks"] = message.blocks
        try:
            response = await self._http_client.post(
                channel.webhook_url.get_secret_value(),
                json=body,
                timeout=_SEND_TIMEOUT_SECONDS,
            )
        except httpx2.HTTPError as exc:
            await self._fail(message, type(exc).__name__)
            return
        if not response.is_success:
            await self._fail(
                message, f"upstream_status {response.status_code}", response.status_code
            )
            return
        await self._outbox.mark_delivered(message.message_id)
        logger.info(
            "notifications.delivered",
            channel=message.channel,
            source=message.source,
            attempts=message.attempts + 1,
        )

    async def _fail(
        self, message: PendingMessage, reason: str, upstream_status: int | None = None
    ) -> None:
        attempts = message.attempts + 1
        abandon = attempts >= MAX_ATTEMPTS or reason == "channel_not_configured"
        retry_at = None if abandon else time.time() + retry_delay_seconds(attempts)
        await self._outbox.mark_failed(
            message.message_id, error=reason, retry_at=retry_at
        )
        fields = {
            "channel": message.channel,
            "source": message.source,
            "reason": reason,
            "upstream_status": upstream_status,
            "attempts": attempts,
        }
        if abandon:
            logger.warning("notifications.delivery_abandoned", **fields)
        else:
            logger.warning("notifications.delivery_failed", **fields)
