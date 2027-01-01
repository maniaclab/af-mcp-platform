"""``af-mcp-broker report daily``: gather the daily status report and enqueue it for the configured channels (issue #662).

Run by the chart's daily-report CronJob with the broker's settings the
report reads (the chart's af-mcp-platform.broker.dailyReportEnv), no channel
credential among them. It writes one message per channel in
``REPORT_DAILY_CHANNELS`` to the notification outbox and exits; the broker
replicas' outbox workers deliver them. Each message's ``source`` is ``report.daily:<UTC
date>``, and a message is added only when the outbox holds none with its
source and channel (``PostgresOutbox.enqueue_once``), so a retried or
repeated run on the same UTC day adds nothing. ``force`` adds them anyway,
for a test resend.

Exit codes: 0 when the report was enqueued or had already been sent today,
1 when it could not be enqueued, 2 when no channel is configured.
"""

from __future__ import annotations

import socket
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx2
import structlog

from af_mcp_broker._version import version as __version__
from af_mcp_broker.errors import require
from af_mcp_broker.notifications.store import PostgresNotificationStore
from af_mcp_broker.postgres import open_pool
from af_mcp_broker.reports.daily import (
    DailyReportOptions,
    build_daily_report,
    daily_report_messages,
)
from af_mcp_broker.reports.sources import open_daily_report_source
from af_mcp_broker.shared_state import build_shared_state

if TYPE_CHECKING:
    from af_mcp_broker.config import Settings

log = structlog.get_logger(__name__)


async def run_daily_report(
    settings: Settings, *, force: bool, now: datetime | None = None
) -> int:
    """Gather today's report and enqueue it once per channel (every time with *force*); return the process exit code."""
    if not settings.report_daily_channels:
        log.error("report.daily.refused", reason="REPORT_DAILY_CHANNELS is empty")
        return 2
    now = now or datetime.now(tz=UTC)
    options = DailyReportOptions(
        host=settings.report_gateway_host or "the gateway",
        version=__version__,
        sent_by=socket.gethostname(),
        include_users=settings.report_daily_include_users,
        credmon_enabled=settings.credmon_enabled,
        feedback_enabled=settings.feedback_enabled,
    )
    channels = {channel.name: channel for channel in settings.notification_channels}
    try:
        async with AsyncExitStack() as stack:
            http_client = await stack.enter_async_context(
                httpx2.AsyncClient(timeout=10.0)
            )
            # One pool for every store the report reads and writes, closed
            # after them (issue #670).
            pool = require(
                await open_pool(settings, stack),
                "REPORT_DAILY_CHANNELS needs Postgres, so the platform pool is open",
            )
            notifications = PostgresNotificationStore(pool)
            await notifications.start()
            outbox = notifications.outbox()
            # The replicas' shared state store, where each service's status
            # is recorded; without one that status never leaves a replica.
            shared_state = None
            if settings.shared_state_url:
                shared_state = build_shared_state(
                    settings.shared_state_url,
                    key_prefix=settings.shared_state_key_prefix,
                )
                stack.push_async_callback(shared_state.close)
            source = await open_daily_report_source(
                settings, pool, outbox, http_client, shared_state
            )
            report = await build_daily_report(source, options, now=now)
            messages = daily_report_messages(
                report, channels, settings.report_daily_channels
            )
            if force:
                await outbox.enqueue(messages)
                added = messages
            else:
                added = await outbox.enqueue_once(messages)
    except Exception:
        log.exception("report.daily.failed")
        return 1
    added_channels = [m.channel for m in added]
    log.info(
        "report.daily.enqueued",
        day=report.day,
        channels=added_channels,
        skipped=[m.channel for m in messages if m.channel not in added_channels],
        forced=force,
        unavailable=list(report.unavailable),
    )
    return 0
