"""The daily status report (issue #662) against a real ephemeral Postgres: the store reads it is built from, and ``run_daily_report`` enqueuing one message per channel exactly once per UTC day unless forced.

The outbox, feedback and usage tables are shared by every test in this
session's database, so each test here empties them first.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import asyncpg
import httpx2
import pytest
import structlog.testing
from usage_postgres_support import _record

from af_mcp_broker.config import Settings
from af_mcp_broker.feedback.store import PostgresFeedbackStore
from af_mcp_broker.notifications.outbox import OutboxMessage
from af_mcp_broker.notifications.store import PostgresNotificationStore
from af_mcp_broker.reports.run import run_daily_report
from af_mcp_broker.reports.sources import SERVICES_WITHOUT_SHARED_STATE
from af_mcp_broker.service_registry import service_list_failure_key
from af_mcp_broker.shared_state import RedisSharedState
from af_mcp_broker.usage import UsageCallCount
from af_mcp_broker.usage.postgres import PostgresUsageStore
from af_mcp_broker.wiring.lifecycle import start_notifications

if TYPE_CHECKING:
    from pathlib import Path

_NOW = datetime(2026, 12, 6, 15, 0, tzinfo=UTC)
_TABLES = (
    "af_mcp_notification_outbox, af_mcp_feedback_reports, "
    "af_mcp_usage_events, af_mcp_usage_daily, af_mcp_usage_daily_content"
)


@pytest.fixture
async def notifications(postgres_pool: asyncpg.Pool) -> PostgresNotificationStore:
    """A started notification store, the feedback and usage tables created, and every table the report reads emptied."""
    await PostgresUsageStore(postgres_pool).start()
    store = PostgresNotificationStore(postgres_pool)
    await store.start()
    await PostgresFeedbackStore(postgres_pool).start()
    await postgres_pool.execute(f"TRUNCATE {_TABLES} CASCADE")
    return store


@pytest.fixture
async def feedback(
    postgres_pool: asyncpg.Pool, notifications: PostgresNotificationStore
) -> PostgresFeedbackStore:
    """A started feedback store over empty tables, beside the outbox."""
    store = PostgresFeedbackStore(postgres_pool)
    await store.start()
    return store


async def _report(
    store: PostgresFeedbackStore, *, category: str, created_at: float, status: str
) -> None:
    report_id = await store.insert_report(
        reporter_subject="sub-reporter",
        category=category,
        service=None,
        summary="s",
        details="d",
        audit_ids=(),
        context={},
        idempotency_key=None,
        via="human",
    )
    await store._pool.execute(
        "UPDATE af_mcp_feedback_reports SET created_at = $2, status = $3 "
        "WHERE report_id = $1::uuid",
        report_id,
        created_at,
        status,
    )


async def test_the_feedback_summary_counts_new_open_and_oldest(
    feedback: PostgresFeedbackStore,
) -> None:
    now = time.time()
    await _report(
        feedback, category="broken_tool", created_at=now - 60, status="submitted"
    )
    await _report(feedback, category="other", created_at=now - 120, status="resolved")
    await _report(
        feedback, category="other", created_at=now - 5 * 86400, status="triaged"
    )

    summary = await feedback.summary(since=now - 86400)

    assert summary.new == 2
    assert summary.open == 2
    assert summary.oldest_open_at == pytest.approx(now - 5 * 86400)
    assert summary.new_by_category == {"broken_tool": 1, "other": 1}


async def test_an_empty_inbox_has_no_oldest_open_report(
    feedback: PostgresFeedbackStore,
) -> None:
    summary = await feedback.summary(since=0.0)
    assert (summary.new, summary.open, summary.oldest_open_at) == (0, 0, None)
    assert summary.new_by_category == {}


async def test_usage_calls_since_groups_raw_rows_after_the_moment(
    postgres_pool: asyncpg.Pool, feedback: PostgresFeedbackStore
) -> None:
    store = PostgresUsageStore(postgres_pool)
    await store.start()
    now = datetime.now(tz=UTC)
    await store.record_many(
        [
            _record(audit_id="a1", subject="alice"),
            _record(audit_id="a2", subject="alice"),
            _record(audit_id="a3", subject="alice", outcome="error"),
            _record(
                audit_id="old",
                subject="bob",
                timestamp=(now - timedelta(hours=25)).timestamp(),
            ),
        ]
    )
    calls = await store.calls_since(now - timedelta(hours=24))

    assert sorted(calls, key=lambda c: c.outcome) == [
        UsageCallCount("alice", "rucio", "rucio_list_dids", "error", 1),
        UsageCallCount("alice", "rucio", "rucio_list_dids", "success", 2),
    ]


async def test_outbox_counts_delivered_abandoned_and_waiting(
    notifications: PostgresNotificationStore,
) -> None:
    outbox = notifications.outbox()
    await outbox.enqueue(
        [OutboxMessage(channel=c, source="test", text="t") for c in "abc"]
    )
    [first, second, _] = await outbox.claim_due(10, 60.0)
    await outbox.mark_delivered(first.message_id)
    await outbox.mark_failed(second.message_id, error="x", retry_at=None)

    counts = await outbox.counts_since(time.time() - 60)

    assert (counts.delivered, counts.abandoned, counts.pending) == (1, 1, 1)
    assert (await outbox.counts_since(time.time() + 60)).delivered == 0


async def test_enqueue_once_skips_a_message_already_in_the_outbox(
    notifications: PostgresNotificationStore,
) -> None:
    outbox = notifications.outbox()
    first = OutboxMessage(channel="ops", source="report.daily:2026-12-06", text="1")
    other_day = OutboxMessage(channel="ops", source="report.daily:2026-12-07", text="2")

    assert await outbox.enqueue_once([first]) == [first]
    assert await outbox.enqueue_once([first, other_day]) == [other_day]


# run_daily_report: the whole command against the session database.


@pytest.fixture
def settings(
    postgres_dsn: str,
    shared_state_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Settings:
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_OPS", "https://hooks.example/ops")
    monkeypatch.setenv("NOTIFICATION_MAILGUN_API_KEY_ADMINS_MAIL", "key-x")
    services = tmp_path / "services.yaml"
    services.write_text(
        "services:\n"
        "  - name: rucio\n"
        "    url: http://rucio.invalid/mcp\n"
        "    exclude_tools:\n"
        "      delete_rule: Deletes replicas.\n"
        "  - name: panda\n"
        "    url: http://panda.invalid/mcp\n"
    )
    return Settings(
        _env_file=None,
        services_file=str(services),
        shared_state_url=shared_state_url,
        # A prefix per test keeps parallel tests on the session's server apart.
        shared_state_key_prefix=f"test-{uuid.uuid4().hex}:",
        usage_store_backend="postgres",
        postgres_dsn=postgres_dsn,
        maintenance_mode_backend="postgres",
        feedback_enabled=True,
        notification_channels=[
            {"name": "ops", "type": "slack"},
            {
                "name": "admins-mail",
                "type": "mailgun",
                "mailgun": {
                    "domain": "mg.example.org",
                    "from": "AF <noreply@mg.example.org>",
                    "to": ["admins@example.org"],
                },
            },
        ],
        report_daily_channels=["ops", "admins-mail"],
        report_gateway_host="mcp.example.org",
    )


async def _outbox_rows(dsn: str) -> list[dict[str, Any]]:
    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(
            "SELECT channel, source, text, subject, html "
            "FROM af_mcp_notification_outbox ORDER BY id"
        )
    finally:
        await conn.close()
    return [dict(row) for row in rows]


async def _record_list_failure(settings: Settings, service: str, reason: str) -> None:
    """Write *service*'s service-wide listing failure the way a broker replica does."""
    assert settings.shared_state_url
    store = RedisSharedState(
        settings.shared_state_url, key_prefix=settings.shared_state_key_prefix
    )
    try:
        await store.set(service_list_failure_key(service), reason, 60)
    finally:
        await store.close()


async def test_the_report_is_enqueued_once_per_channel(
    settings: Settings, postgres_dsn: str, feedback: PostgresFeedbackStore
) -> None:
    await _record_list_failure(settings, "rucio", "timeout")
    with structlog.testing.capture_logs() as logs:
        assert await run_daily_report(settings, force=False, now=_NOW) == 0

    ops, mail = await _outbox_rows(postgres_dsn)
    assert (ops["channel"], mail["channel"]) == ("ops", "admins-mail")
    assert {ops["source"], mail["source"]} == {"report.daily:2026-12-06"}
    assert ops["text"].startswith("```\nDaily status report for mcp.example.org")
    assert ops["subject"] is None
    assert mail["subject"] == "Daily status report for mcp.example.org (2026-12-06)"
    assert (
        "SERVICES\n"
        "rucio: unavailable (timeout), excluded tools 1\n"
        "panda: available, excluded tools 0\n"
    ) in mail["text"]
    assert "maintenance mode: off\n" in mail["text"]
    assert "<h2" in mail["html"]
    [enqueued] = [e for e in logs if e["event"] == "report.daily.enqueued"]
    assert enqueued == {
        "event": "report.daily.enqueued",
        "log_level": "info",
        "day": "2026-12-06",
        "channels": ["ops", "admins-mail"],
        "skipped": [],
        "forced": False,
        "unavailable": [],
    }


async def test_the_report_opens_one_pool_of_the_configured_size_and_closes_it(
    settings: Settings,
    feedback: PostgresFeedbackStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #670: every store the report reads and writes shares one pool, so the job pod holds at most POSTGRES_POOL_MAX_SIZE connections."""
    pools: list[asyncpg.Pool] = []
    real_create_pool = asyncpg.create_pool

    def _create_pool(*args: Any, **kwargs: Any) -> asyncpg.Pool:
        pools.append(real_create_pool(*args, **kwargs))
        return pools[-1]

    monkeypatch.setattr(asyncpg, "create_pool", _create_pool)
    sized = settings.model_copy(update={"postgres_pool_max_size": 3})

    assert await run_daily_report(sized, force=False, now=_NOW) == 0

    (pool,) = pools
    assert pool.get_max_size() == 3
    assert pool.is_closing()


async def test_in_memory_stores_make_sections_say_what_to_change(
    settings: Settings, postgres_dsn: str, feedback: PostgresFeedbackStore
) -> None:
    in_memory = settings.model_copy(
        update={
            "usage_store_backend": "in_memory",
            "maintenance_mode_backend": "in_memory",
            "shared_state_url": None,
        }
    )
    with structlog.testing.capture_logs() as logs:
        assert await run_daily_report(in_memory, force=False, now=_NOW) == 0

    _, mail = await _outbox_rows(postgres_dsn)
    assert (
        "USAGE\nNot available with the in-memory usage store: set "
        "USAGE_STORE_BACKEND (chart value broker.usage.backend) to postgres.\n"
    ) in mail["text"]
    assert (
        "maintenance mode: Not available with the in-memory maintenance-mode "
        "store: set MAINTENANCE_MODE_BACKEND (chart value "
        "broker.maintenanceMode.backend) to postgres or vault.\n"
    ) in mail["text"]
    assert f"SERVICES\n{SERVICES_WITHOUT_SHARED_STATE}\n" in mail["text"]
    [enqueued] = [e for e in logs if e["event"] == "report.daily.enqueued"]
    assert enqueued["unavailable"] == ["services", "usage", "top error signatures"]
    assert not [e for e in logs if e["event"] == "report.daily.section_failed"]


async def test_error_signatures_are_counts_without_text_audit_ids_or_subjects(
    settings: Settings,
    postgres_dsn: str,
    postgres_pool: asyncpg.Pool,
    feedback: PostgresFeedbackStore,
) -> None:
    store = PostgresUsageStore(postgres_pool)
    at = (_NOW - timedelta(hours=1)).timestamp()
    await store.record_many(
        [
            _record(
                audit_id=f"audit-{i}",
                subject=subject,
                action="rucio_get_did",
                outcome="error",
                error_class="backend_error",
                error=f"Data identifier 'user.secret:file{i}.root' not found",
                timestamp=at,
            )
            for i, subject in enumerate(["sub-alice", "sub-bob", "sub-alice"])
        ]
    )

    assert await run_daily_report(settings, force=False, now=_NOW) == 0

    _, mail = await _outbox_rows(postgres_dsn)
    assert (
        "TOP ERROR SIGNATURES\n"
        "most frequent (24 h):\n"
        "  rucio: tool rucio_get_did, error class backend_error, errors 3, "
        "users 2, recurring no\n"
    ) in mail["text"]
    for body in (mail["text"], mail["html"]):
        for secret in ("user.secret", "not found", "audit-", "sub-alice", "<str>"):
            assert secret not in body


async def test_an_unreachable_shared_store_fails_only_the_services_section(
    settings: Settings,
    postgres_dsn: str,
    feedback: PostgresFeedbackStore,
    unreachable_shared_state_url: str,
) -> None:
    """The report does not fall back to an empty copy of the status: a store it cannot read makes the section say so."""
    down = settings.model_copy(
        update={"shared_state_url": unreachable_shared_state_url}
    )
    with structlog.testing.capture_logs() as logs:
        assert await run_daily_report(down, force=False, now=_NOW) == 0

    _, mail = await _outbox_rows(postgres_dsn)
    assert "SERVICES\nNot available: reading it failed" in mail["text"]
    [failed] = [e for e in logs if e["event"] == "report.daily.section_failed"]
    assert failed["section"] == "services"
    assert failed["exc_type"] == "SharedStateUnavailableError"
    [enqueued] = [e for e in logs if e["event"] == "report.daily.enqueued"]
    assert enqueued["unavailable"] == ["services"]


async def test_a_second_run_on_the_same_day_enqueues_nothing(
    settings: Settings, postgres_dsn: str, feedback: PostgresFeedbackStore
) -> None:
    assert await run_daily_report(settings, force=False, now=_NOW) == 0
    with structlog.testing.capture_logs() as logs:
        assert (
            await run_daily_report(settings, force=False, now=_NOW + timedelta(hours=8))
            == 0
        )

    assert len(await _outbox_rows(postgres_dsn)) == 2
    [enqueued] = [e for e in logs if e["event"] == "report.daily.enqueued"]
    assert enqueued["channels"] == []
    assert enqueued["skipped"] == ["ops", "admins-mail"]


async def test_the_next_day_enqueues_a_new_report(
    settings: Settings, postgres_dsn: str, feedback: PostgresFeedbackStore
) -> None:
    assert await run_daily_report(settings, force=False, now=_NOW) == 0
    assert (
        await run_daily_report(settings, force=False, now=_NOW + timedelta(days=1)) == 0
    )

    sources = [row["source"] for row in await _outbox_rows(postgres_dsn)]
    assert sources.count("report.daily:2026-12-07") == 2


async def test_force_resends_on_the_same_day(
    settings: Settings, postgres_dsn: str, feedback: PostgresFeedbackStore
) -> None:
    assert await run_daily_report(settings, force=False, now=_NOW) == 0
    with structlog.testing.capture_logs() as logs:
        assert await run_daily_report(settings, force=True, now=_NOW) == 0

    assert len(await _outbox_rows(postgres_dsn)) == 4
    [enqueued] = [e for e in logs if e["event"] == "report.daily.enqueued"]
    assert enqueued["forced"] is True
    assert enqueued["channels"] == ["ops", "admins-mail"]


class TestDailyReportWithoutTheFeedbackInbox:
    """FEEDBACK_ENABLED false (#666): the report needs only the outbox, and the replicas' worker delivers it."""

    async def test_the_report_is_built_enqueued_and_delivered(
        self,
        settings: Settings,
        postgres_dsn: str,
        postgres_pool: asyncpg.Pool,
        notifications: PostgresNotificationStore,
    ) -> None:
        no_inbox = settings.model_copy(update={"feedback_enabled": False})
        with structlog.testing.capture_logs() as logs:
            assert await run_daily_report(no_inbox, force=False, now=_NOW) == 0

        ops, mail = await _outbox_rows(postgres_dsn)
        assert (ops["channel"], mail["channel"]) == ("ops", "admins-mail")
        assert "FEEDBACK" not in mail["text"]
        assert "NOTIFICATIONS\n" in mail["text"]
        [enqueued] = [e for e in logs if e["event"] == "report.daily.enqueued"]
        assert enqueued["unavailable"] == []

        posts: list[str] = []

        def _deliver(request: httpx2.Request) -> httpx2.Response:
            request.read()
            posts.append(str(request.url))
            return httpx2.Response(200, json={"id": "<x@mg.example.org>"})

        # The worker stops (stack) before its HTTP client closes, as in the app.
        async with (
            httpx2.AsyncClient(transport=httpx2.MockTransport(_deliver)) as client,
            AsyncExitStack() as stack,
        ):
            await start_notifications(
                no_inbox, postgres_pool, client, stack, poll_interval_seconds=0.01
            )
            async with asyncio.timeout(5):
                while len(posts) < 2:
                    await asyncio.sleep(0.01)

        assert sorted(posts) == [
            "https://api.mailgun.net/v3/mg.example.org/messages",
            "https://hooks.example/ops",
        ]


async def test_no_channels_refuses_to_run(postgres_dsn: str) -> None:
    with structlog.testing.capture_logs() as logs:
        assert await run_daily_report(Settings(_env_file=None), force=False) == 2
    assert [e["event"] for e in logs] == ["report.daily.refused"]


async def test_an_unreachable_outbox_fails_the_run(settings: Settings) -> None:
    broken = settings.model_copy(
        update={"postgres_dsn": "postgresql://u@127.0.0.1:1/none"}
    )
    with structlog.testing.capture_logs() as logs:
        assert await run_daily_report(broken, force=False, now=_NOW) == 1
    assert "report.daily.failed" in [e["event"] for e in logs]
