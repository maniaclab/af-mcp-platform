"""A new feedback report reaches the operators' channels (issue #587): settings parsed from the environment, the lifespan's start_notifications and start_feedback_service, a real ephemeral Postgres, and the worker posting to webhooks (an httpx2 MockTransport)."""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any

import asyncpg
import httpx2
import pytest

from af_mcp_broker.authorization import EntitlementPolicy
from af_mcp_broker.config import Settings
from af_mcp_broker.feedback import FeedbackDraft
from af_mcp_broker.postgres import open_pool
from af_mcp_broker.service_registry import ServiceRegistry
from af_mcp_broker.shared_state import InMemorySharedState
from af_mcp_broker.usage import InMemoryUsageStore
from af_mcp_broker.wiring.lifecycle import (
    start_feedback_service,
    start_notifications,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from af_mcp_broker.principal import Principal

_SLACK_URL = "https://hooks.slack.example/services/T0/B0/secret-part"
_MATTERMOST_URL = "https://chat.example.org/hooks/secret-part"


@pytest.fixture
async def clean_outbox(postgres_dsn: str) -> None:
    """Empty the session database's outbox, if a previous test created it."""
    conn = await asyncpg.connect(postgres_dsn)
    try:
        await conn.execute("DROP TABLE IF EXISTS af_mcp_notification_outbox")
    finally:
        await conn.close()


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch, postgres_dsn: str) -> Settings:
    monkeypatch.setenv("FEEDBACK_ENABLED", "true")
    monkeypatch.setenv("POSTGRES_DSN", postgres_dsn)
    monkeypatch.setenv("PORTAL_URL", "https://portal.example.org")
    monkeypatch.setenv(
        "NOTIFICATION_CHANNELS",
        json.dumps(
            [
                {"name": "slack-ops", "type": "slack"},
                {"name": "cern-chat", "type": "mattermost"},
            ]
        ),
    )
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_SLACK_OPS", _SLACK_URL)
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_CERN_CHAT", _MATTERMOST_URL)
    monkeypatch.setenv("FEEDBACK_NOTIFY_CHANNELS", "slack-ops,cern-chat")
    return Settings(_env_file=None)


async def test_a_new_report_is_posted_to_every_feedback_channel(
    settings: Settings,
    clean_outbox: None,
    make_principal: Callable[..., Principal],
) -> None:
    posts: dict[str, Any] = {}

    def _hook(request: httpx2.Request) -> httpx2.Response:
        posts[str(request.url)] = json.loads(request.read())
        return httpx2.Response(200)

    # The worker stops (stack) before its HTTP client closes, as in the app.
    async with (
        httpx2.AsyncClient(transport=httpx2.MockTransport(_hook)) as client,
        AsyncExitStack() as stack,
    ):
        pool = await open_pool(settings, stack)
        notifications = await start_notifications(
            settings, pool, client, stack, poll_interval_seconds=0.01
        )
        feedback = await start_feedback_service(
            settings,
            EntitlementPolicy(
                group_permissions={"__authenticated__": ["report_feedback"]}
            ),
            ServiceRegistry(),
            InMemorySharedState(),
            notifications,
            pool,
            InMemoryUsageStore(),
        )
        assert feedback is not None
        report = await feedback.submit(
            make_principal(subject=f"sub-{uuid.uuid4()}"),
            FeedbackDraft(
                category="broken_tool",
                summary="hi @channel <!channel>",
                details="Not in the notification.",
                service=None,
                audit_ids=(),
                client_name=None,
                idempotency_key=None,
            ),
            via="human",
        )
        async with asyncio.timeout(5):
            while len(posts) < 2:
                await asyncio.sleep(0.01)

    slack = posts[_SLACK_URL]["text"]
    mattermost = posts[_MATTERMOST_URL]["text"]
    link = f"https://portal.example.org/triage/?report={report.report_id}"
    assert f"<{link}|Open in Triage>" in slack
    assert f"[Open in Triage]({link})" in mattermost
    assert "<!channel>" not in slack
    assert "@channel" not in mattermost
    for text in (slack, mattermost):
        assert "Not in the notification." not in text

    blocks = posts[_SLACK_URL]["blocks"]
    assert [block["type"] for block in blocks] == [
        "header",
        "section",
        "section",
        "actions",
    ]
    assert blocks[2]["text"] == {
        "type": "plain_text",
        "text": "hi @channel &lt;!channel&gt;",
    }
    [button] = blocks[3]["elements"]
    assert button == {
        "type": "button",
        "text": {"type": "plain_text", "text": "Open in Triage"},
        "url": link,
    }
    assert "blocks" not in posts[_MATTERMOST_URL]
    assert "Not in the notification." not in json.dumps(blocks)


async def test_a_new_report_is_mailed_through_mailgun(
    monkeypatch: pytest.MonkeyPatch,
    postgres_dsn: str,
    clean_outbox: None,
    make_principal: Callable[..., Principal],
) -> None:
    monkeypatch.setenv("FEEDBACK_ENABLED", "true")
    monkeypatch.setenv("POSTGRES_DSN", postgres_dsn)
    monkeypatch.setenv("PORTAL_URL", "https://portal.example.org")
    monkeypatch.setenv(
        "NOTIFICATION_CHANNELS",
        json.dumps(
            [
                {
                    "name": "triage-mail",
                    "type": "mailgun",
                    "mailgun": {
                        "domain": "mg.example.org",
                        "from": "AF gateway <noreply@mg.example.org>",
                        "to": ["triage@example.org"],
                    },
                }
            ]
        ),
    )
    monkeypatch.setenv("NOTIFICATION_MAILGUN_API_KEY_TRIAGE_MAIL", "key-secret-part")
    monkeypatch.setenv("FEEDBACK_NOTIFY_CHANNELS", "triage-mail")
    settings = Settings(_env_file=None)
    requests: list[httpx2.Request] = []

    def _mailgun(request: httpx2.Request) -> httpx2.Response:
        request.read()
        requests.append(request)
        return httpx2.Response(200, json={"id": "<x@mg.example.org>"})

    async with (
        httpx2.AsyncClient(transport=httpx2.MockTransport(_mailgun)) as client,
        AsyncExitStack() as stack,
    ):
        pool = await open_pool(settings, stack)
        notifications = await start_notifications(
            settings, pool, client, stack, poll_interval_seconds=0.01
        )
        feedback = await start_feedback_service(
            settings,
            EntitlementPolicy(
                group_permissions={"__authenticated__": ["report_feedback"]}
            ),
            ServiceRegistry(),
            InMemorySharedState(),
            notifications,
            pool,
            InMemoryUsageStore(),
        )
        assert feedback is not None
        report = await feedback.submit(
            make_principal(subject=f"sub-{uuid.uuid4()}"),
            FeedbackDraft(
                category="broken_tool",
                # One line: a line break is refused at validation (#622); header
                # injection through the subject is pinned by the unit tests.
                summary="<script>x</script> Bcc: victim@example.org",
                details="Not in the notification.",
                service=None,
                audit_ids=(),
                client_name=None,
                idempotency_key=None,
            ),
            via="human",
        )
        async with asyncio.timeout(5):
            while not requests:
                await asyncio.sleep(0.01)

    [request] = requests
    assert str(request.url) == "https://api.mailgun.net/v3/mg.example.org/messages"
    body = request.content.decode()
    link = f"https://portal.example.org/triage/?report={report.report_id}"
    assert f"New feedback report ({report.report_id})\r\n" in body
    assert f"Open in Triage: {link}" in body
    assert f'<a href="{link}">Open in Triage</a>' in body
    assert "&lt;script&gt;x&lt;/script&gt; Bcc: victim@example.org" in body
    assert "<script>" not in body.split('name="html"')[1]
    assert "Not in the notification." not in body
