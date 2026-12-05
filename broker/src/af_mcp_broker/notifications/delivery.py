"""Render notifications into outbox messages, and deliver the outbox to the channels' webhooks and Mailgun (issues #587, #606).

``Notifier`` is the one entry point a feature uses: it takes channel names and
a ``Notice`` and returns one rendered ``OutboxMessage`` per channel, which the
feature enqueues in its own transaction. ``NotificationWorker`` sends them in
the background, so a slow or failing webhook never fails the request that
caused the notification. Destinations come only from operator configuration
(``NOTIFICATION_CHANNELS``), never from a request.

A webhook URL is a credential: it is never logged, and a failure is recorded
by its HTTP status or exception type only, since an HTTP library's error
text can quote the URL. A Mailgun API key is a credential too, and a mail's
addresses are personal data: neither is logged, and Mailgun's error body,
which can quote them, is not read.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING

import httpx2
import structlog

from af_mcp_broker.notifications.formatting import render, render_blocks, render_mail
from af_mcp_broker.notifications.outbox import OutboxMessage

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from af_mcp_broker.config import MailgunChannelConfig, NotificationChannelConfig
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

# Mailgun answers 429 when a rate limit is exceeded and 420 when the
# /messages recipients limit is; those and every 5xx are retried. Any other
# 4xx (a wrong API key, domain or region, or a malformed message) fails the
# same way on every retry, so the message is abandoned at once, with a
# detail naming what to check.
# https://documentation.mailgun.com/docs/mailgun/api-reference/api-overview
_MAILGUN_RETRIED_4XX = frozenset({420, 429})
_MAILGUN_REJECTION_DETAILS = {
    400: "Mailgun rejected the message as malformed",
    401: "Mailgun rejected the API key; check the channel's API key Secret",
    403: (
        "Mailgun refused the API key for this domain; check the key's "
        "permissions and the channel's domain"
    ),
    404: (
        "Mailgun does not know the domain at this API base URL; check the "
        "channel's domain and its region (api_base_url)"
    ),
}
_MAILGUN_REJECTION_DEFAULT = "Mailgun refused the request"
# Mailgun's basic-auth user name; the password is the API key.
# https://documentation.mailgun.com/docs/mailgun/api-reference/authentication
_MAILGUN_USER = "api"


class Notifier:
    """Render a ``Notice`` once per named channel."""

    def __init__(self, channels: Mapping[str, NotificationChannelConfig]) -> None:
        self._channels = channels

    def messages(
        self, channel_names: Iterable[str], notice: Notice, *, source: str
    ) -> list[OutboxMessage]:
        """Return one message per channel in *channel_names*, rendered for its type; boot validation guarantees every name is defined."""
        messages = []
        for name in channel_names:
            channel_type = self._channels[name].type
            mail = render_mail(channel_type, notice)
            messages.append(
                OutboxMessage(
                    channel=name,
                    source=source,
                    text=render(channel_type, notice),
                    blocks=render_blocks(channel_type, notice),
                    subject=None if mail is None else mail.subject,
                    html=None if mail is None else mail.html,
                )
            )
        return messages


def retry_delay_seconds(attempts: int) -> float:
    """Return the wait before the next send after *attempts* failures."""
    return min(_FIRST_RETRY_SECONDS * 2 ** (attempts - 1), _MAX_RETRY_SECONDS)


class NotificationWorker:
    """Deliver due outbox messages to their channels' webhooks or Mailgun, until cancelled."""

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
            await self._fail(message, "channel_not_configured", abandon=True)
            return
        # Boot validation gives a mailgun channel, and only one, its settings.
        mailgun = channel.mailgun
        subject = message.subject
        if mailgun is not None and subject is None:
            # Queued while the channel had a chat type: there is no mail to send.
            await self._fail(message, "message_not_rendered_for_channel", abandon=True)
            return
        try:
            if mailgun is not None and subject is not None:
                response = await self._post_mail(channel, mailgun, subject, message)
            else:
                response = await self._post_webhook(channel, message)
        except httpx2.HTTPError as exc:
            await self._fail(message, type(exc).__name__)
            return
        if not response.is_success:
            status = response.status_code
            rejected = (
                mailgun is not None
                and 400 <= status < 500
                and status not in _MAILGUN_RETRIED_4XX
            )
            await self._fail(
                message,
                f"upstream_status {status}",
                status,
                abandon=rejected,
                detail=(
                    _MAILGUN_REJECTION_DETAILS.get(status, _MAILGUN_REJECTION_DEFAULT)
                    if rejected
                    else None
                ),
            )
            return
        await self._outbox.mark_delivered(message.message_id)
        logger.info(
            "notifications.delivered",
            channel=message.channel,
            source=message.source,
            attempts=message.attempts + 1,
        )

    async def _post_webhook(
        self, channel: NotificationChannelConfig, message: PendingMessage
    ) -> httpx2.Response:
        # With blocks, Slack shows them and uses "text" for notifications.
        body: dict[str, object] = {"text": message.text}
        if message.blocks is not None:
            body["blocks"] = message.blocks
        return await self._http_client.post(
            channel.webhook_url.get_secret_value(),
            json=body,
            timeout=_SEND_TIMEOUT_SECONDS,
        )

    async def _post_mail(
        self,
        channel: NotificationChannelConfig,
        mailgun: MailgunChannelConfig,
        subject: str,
        message: PendingMessage,
    ) -> httpx2.Response:
        # multipart/form-data, the encoding Mailgun's send reference
        # documents; a (None, value) part is a plain form field, and each
        # recipient is its own "to" field.
        # https://documentation.mailgun.com/docs/mailgun/api-reference/send/mailgun/messages/post-v3--domain-name--messages
        fields = [
            ("from", mailgun.sender),
            *(("to", recipient) for recipient in mailgun.recipients),
            ("subject", subject),
            ("text", message.text),
        ]
        if message.html is not None:
            fields.append(("html", message.html))
        return await self._http_client.post(
            mailgun.messages_url,
            files=[(name, (None, value)) for name, value in fields],
            auth=(_MAILGUN_USER, channel.api_key.get_secret_value()),
            timeout=_SEND_TIMEOUT_SECONDS,
        )

    async def _fail(
        self,
        message: PendingMessage,
        reason: str,
        upstream_status: int | None = None,
        *,
        abandon: bool = False,
        detail: str | None = None,
    ) -> None:
        """Record a failed send: retry it later, or abandon it when *abandon* is set or it has failed ``MAX_ATTEMPTS`` times."""
        attempts = message.attempts + 1
        abandon = abandon or attempts >= MAX_ATTEMPTS
        retry_at = None if abandon else time.time() + retry_delay_seconds(attempts)
        await self._outbox.mark_failed(
            message.message_id, error=reason, retry_at=retry_at
        )
        fields: dict[str, object] = {
            "channel": message.channel,
            "source": message.source,
            "reason": reason,
            "upstream_status": upstream_status,
            "attempts": attempts,
        }
        if detail is not None:
            fields["detail"] = detail
        if abandon:
            logger.warning("notifications.delivery_abandoned", **fields)
        else:
            logger.warning("notifications.delivery_failed", **fields)
