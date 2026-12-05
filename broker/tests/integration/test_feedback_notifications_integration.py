"""A new feedback report reaches the operators' channels (issue #587): settings parsed from the environment, the lifespan's start_feedback_service, a real ephemeral Postgres, and the worker posting to webhooks (an httpx2 MockTransport)."""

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
from af_mcp_broker.service_registry import ServiceRegistry
from af_mcp_broker.shared_state import InMemorySharedState
from af_mcp_broker.wiring.lifecycle import start_feedback_service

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
    monkeypatch.setenv("FEEDBACK_POSTGRES_DSN", postgres_dsn)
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
        feedback = await start_feedback_service(
            settings,
            EntitlementPolicy(
                group_permissions={"__authenticated__": ["report_feedback"]}
            ),
            ServiceRegistry(),
            InMemorySharedState(),
            client,
            stack,
            notification_poll_interval_seconds=0.01,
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
