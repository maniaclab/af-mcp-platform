"""The daily status report (issue #662) built from a fake source: its sections, what an unavailable section says, the top-users opt-in, the text layout and the HTML escaping."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import structlog.testing

from af_mcp_broker.config import NotificationChannelConfig
from af_mcp_broker.feedback.models import FeedbackSummary
from af_mcp_broker.maintenance import MaintenanceState
from af_mcp_broker.notifications.outbox import OutboxCounts
from af_mcp_broker.reports.daily import (
    DailyReportOptions,
    DailyReportSource,
    ErrorSignature,
    ReportSourceUnavailableError,
    ServiceLine,
    build_daily_report,
    daily_report_messages,
    handoff_prompt,
    render_html,
    render_text,
)
from af_mcp_broker.usage import UsageCallCount

if TYPE_CHECKING:
    from collections.abc import Collection

    import pytest

_NOW = datetime(2026, 12, 6, 15, 0, tzinfo=UTC)
_HOSTILE_NAME = "<b>Eve</b> & <!channel>"


def _calls(
    subject: str, service: str, method: str, outcome: str, calls: int
) -> UsageCallCount:
    return UsageCallCount(
        subject=subject, service=service, method=method, outcome=outcome, calls=calls
    )


class _FakeSource(DailyReportSource):
    """Answers every section from fixed data; a name in *failing* raises instead, and a name in *not_configured* says why it cannot be read."""

    def __init__(
        self,
        *,
        failing: frozenset[str] = frozenset(),
        not_configured: dict[str, str] | None = None,
    ) -> None:
        self.failing = failing
        self.not_configured = not_configured or {}
        self.usage_since: datetime | None = None
        self.signatures_read: tuple[datetime, datetime, int] | None = None
        self.named: list[str] = []

    def _maybe_fail(self, name: str) -> None:
        if name in self.not_configured:
            raise ReportSourceUnavailableError(self.not_configured[name])
        if name in self.failing:
            raise RuntimeError(f"{name} is down")

    async def maintenance(self) -> MaintenanceState:
        self._maybe_fail("maintenance")
        return MaintenanceState(
            enabled=True, reason="upgrade", enabled_by="admin", enabled_at=0.0
        )

    async def services(self) -> list[ServiceLine]:
        self._maybe_fail("services")
        return [
            ServiceLine(name="rucio", status="available", excluded_tools=2),
            ServiceLine(name="condor", status="unavailable", excluded_tools=0),
        ]

    async def usage_calls(self, since: datetime) -> list[UsageCallCount]:
        self._maybe_fail("usage")
        self.usage_since = since
        return [
            _calls("alice", "rucio", "rucio_list_dids", "success", 40),
            _calls("alice", "rucio", "rucio_get_did", "error", 3),
            _calls("bob", "condor", "condor_submit_job", "success", 10),
            _calls("bob", "condor", "condor_submit_job", "error", 5),
            _calls("eve", "ami", "ami_list_datasets", "success", 1),
            _calls("carol", "fs", "fs_read", "success", 2),
            _calls("dave", "jhub", "jhub_list_sites", "success", 2),
            _calls("frank", "aos", "aos_query", "success", 1),
        ]

    async def error_signatures(
        self, since: datetime, until: datetime, limit: int
    ) -> list[ErrorSignature]:
        # The usage store backs both, as in BrokerDailyReportSource.
        if "usage" in self.not_configured:
            self._maybe_fail("usage")
        self._maybe_fail("error_signatures")
        self.signatures_read = (since, until, limit)
        return [
            ErrorSignature(
                service="condor",
                method="condor_submit_job",
                error_class="backend_error",
                errors=5,
                users=1,
                recurring=True,
            ),
            ErrorSignature(
                service="rucio",
                method="rucio_get_did",
                error_class=None,
                errors=3,
                users=1,
                recurring=False,
            ),
        ]

    async def active_users_7d(self) -> int:
        self._maybe_fail("active_users_7d")
        return 9

    async def display_names(self, subjects: Collection[str]) -> dict[str, str]:
        self._maybe_fail("display_names")
        self.named = list(subjects)
        return {"alice": "Alice Example", "eve": _HOSTILE_NAME}

    async def feedback(self, since: float) -> FeedbackSummary:
        self._maybe_fail("feedback")
        return FeedbackSummary(
            new=3,
            open=4,
            oldest_open_at=(_NOW - timedelta(days=2, hours=5)).timestamp(),
            new_by_category={"broken_tool": 2, "other": 1},
        )

    async def credmon_status(self) -> dict[str, Any] | None:
        self._maybe_fail("credmon")
        return {
            "outcome": "partial",
            "finished_at": (_NOW - timedelta(minutes=30)).timestamp(),
            "last_success_at": (_NOW - timedelta(minutes=30)).timestamp(),
            "stored": {"x509": 10, "krb5": 4},
            "not_linked": {"x509": 2, "krb5": 0},
            "not_entitled": {"x509": 1},
            "removed": {"krb5": 1},
            "failed": {"x509": 1},
        }

    async def outbox(self, since: float) -> OutboxCounts:
        self._maybe_fail("outbox")
        return OutboxCounts(delivered=12, abandoned=1, pending=0)


def _options(
    *,
    include_users: bool = False,
    credmon_enabled: bool = True,
    feedback_enabled: bool = True,
) -> DailyReportOptions:
    return DailyReportOptions(
        host="mcp.example.org",
        version="1.2.3",
        sent_by="daily-report-abc",
        include_users=include_users,
        credmon_enabled=credmon_enabled,
        feedback_enabled=feedback_enabled,
    )


async def _text(source: _FakeSource | None = None, **options: bool) -> str:
    report = await build_daily_report(
        source or _FakeSource(), _options(**options), now=_NOW
    )
    return render_text(report)


async def test_the_text_report_layout() -> None:
    assert await _text() == (
        "Daily status report for mcp.example.org (2026-12-06)\n"
        "Covers the 24 hours to 2026-12-06 15:00 UTC.\n"
        "\n"
        "GATEWAY\n"
        "version: 1.2.3\n"
        "sent by: daily-report-abc\n"
        "maintenance mode: on (upgrade)\n"
        "\n"
        "SERVICES\n"
        "rucio: available, excluded tools 2\n"
        "condor: unavailable, excluded tools 0\n"
        "\n"
        "USAGE\n"
        "tool calls: 64\n"
        "calls by outcome:\n"
        "  success: 56\n"
        "  error: 8\n"
        "active users (24 h): 6\n"
        "active users (7 d): 9\n"
        "busiest services:\n"
        "  rucio: 43\n"
        "  condor: 15\n"
        "  fs: 2\n"
        "  jhub: 2\n"
        "  ami: 1\n"
        "busiest tools:\n"
        "  rucio_list_dids: 40\n"
        "  condor_submit_job: 15\n"
        "  rucio_get_did: 3\n"
        "  fs_read: 2\n"
        "  jhub_list_sites: 2\n"
        "errors by service:\n"
        "  condor: 5\n"
        "  rucio: 3\n"
        "\n"
        "TOP ERROR SIGNATURES\n"
        "most frequent (24 h):\n"
        "  condor: tool condor_submit_job, error class backend_error, errors 5, "
        "users 1, recurring yes\n"
        "  rucio: tool rucio_get_did, error class unclassified, errors 3, "
        "users 1, recurring no\n"
        "\n"
        "FEEDBACK\n"
        "new reports (24 h): 3\n"
        "open reports: 4\n"
        "oldest open report: 2 d 5 h\n"
        "new reports by category:\n"
        "  broken_tool: 2\n"
        "  other: 1\n"
        "\n"
        "CREDMON\n"
        "last sync: 2026-12-06 14:30 UTC (partial)\n"
        "last success: 2026-12-06 14:30 UTC\n"
        "credentials by kind:\n"
        "  krb5: stored 4, not linked 0, not entitled 0, removed 1, failed 0\n"
        "  x509: stored 10, not linked 2, not entitled 1, removed 0, failed 1\n"
        "\n"
        "NOTIFICATIONS\n"
        "delivered (24 h): 12\n"
        "abandoned (24 h): 1\n"
        "waiting: 0\n"
        "\n"
        "INVESTIGATE WITH AN AGENT\n"
        f"{handoff_prompt(_NOW - timedelta(hours=24), _NOW)}\n"
    )


async def test_error_signatures_read_the_report_window_and_the_top_five() -> None:
    source = _FakeSource()
    await _text(source)
    assert source.signatures_read == (_NOW - timedelta(hours=24), _NOW, 5)


async def test_failing_error_signatures_say_so_and_the_rest_still_renders() -> None:
    text = await _text(_FakeSource(failing=frozenset({"error_signatures"})))

    assert f"TOP ERROR SIGNATURES\n{_FAILED}\n" in text
    assert "USAGE\ntool calls: 64\n" in text
    assert "INVESTIGATE WITH AN AGENT\n" in text


def test_the_handoff_prompt_names_the_window_and_is_short() -> None:
    prompt = handoff_prompt(
        datetime(2026, 12, 12, 15, 0, tzinfo=UTC),
        datetime(2026, 12, 13, 15, 0, tzinfo=UTC),
    )

    assert "since=2026-12-12T15:00:00Z" in prompt
    assert "until=2026-12-13T15:00:00Z" in prompt
    assert "\n" not in prompt
    # Two or three sentences, copy/paste-ready.
    assert 2 <= len(re.findall(r"[.!?](?:\s|$)", prompt)) <= 3


async def test_usage_reads_the_24_hours_before_now() -> None:
    source = _FakeSource()
    await _text(source)
    assert source.usage_since == _NOW - timedelta(hours=24)


_FAILED = (
    "Not available: reading it failed; the report job's "
    "report.daily.section_failed log line says why."
)
_IN_MEMORY_USAGE = (
    "Not available with the in-memory usage store: set USAGE_STORE_BACKEND "
    "(chart value broker.usage.backend) to postgres."
)


async def test_a_failing_section_says_so_and_the_rest_still_renders() -> None:
    text = await _text(_FakeSource(failing=frozenset({"services", "feedback"})))

    assert f"SERVICES\n{_FAILED}\n" in text
    assert f"FEEDBACK\n{_FAILED}\n" in text
    assert "USAGE\ntool calls: 64\n" in text
    assert "NOTIFICATIONS\ndelivered (24 h): 12\n" in text


async def test_a_failing_field_says_so_in_its_section() -> None:
    text = await _text(
        _FakeSource(failing=frozenset({"maintenance", "active_users_7d"}))
    )

    assert f"maintenance mode: {_FAILED}\n" in text
    assert f"active users (7 d): {_FAILED}\n" in text


async def test_the_report_lists_its_unavailable_sections() -> None:
    source = _FakeSource(failing=frozenset({"outbox"}))
    with structlog.testing.capture_logs() as logs:
        report = await build_daily_report(source, _options(), now=_NOW)

    assert f"NOTIFICATIONS\n{_FAILED}\n" in render_text(report)
    assert report.unavailable == ("notifications",)
    assert logs == [
        {
            "event": "report.daily.section_failed",
            "log_level": "warning",
            "section": "outbox",
            "exc_type": "RuntimeError",
            "error": "outbox is down",
        }
    ]


async def test_a_section_the_deployment_cannot_serve_says_how_to_fix_it() -> None:
    source = _FakeSource(not_configured={"usage": _IN_MEMORY_USAGE})
    with structlog.testing.capture_logs() as logs:
        report = await build_daily_report(
            source, _options(include_users=True), now=_NOW
        )
    text = render_text(report)

    assert f"USAGE\n{_IN_MEMORY_USAGE}\n" in text
    assert f"TOP USERS\n{_IN_MEMORY_USAGE}\n" in text
    assert report.unavailable == ("usage", "top error signatures", "top users")
    # The deployment's choice, not a failure: logged once per read at info.
    assert {(log["event"], log["log_level"]) for log in logs} == {
        ("report.daily.section_unavailable", "info")
    }
    assert {log["detail"] for log in logs} == {_IN_MEMORY_USAGE}


async def test_a_field_the_deployment_cannot_serve_says_how_to_fix_it() -> None:
    reason = "Not available with the in-memory maintenance-mode store: set it."
    text = await _text(_FakeSource(not_configured={"maintenance": reason}))

    assert f"maintenance mode: {reason}\n" in text


async def test_credmon_is_left_out_when_it_is_not_enabled() -> None:
    assert "CREDMON" not in await _text(credmon_enabled=False)


async def test_feedback_is_left_out_when_the_inbox_is_not_enabled() -> None:
    """The report needs only the outbox (#666); the inbox is not read without FEEDBACK_ENABLED."""
    source = _FakeSource(failing=frozenset({"feedback"}))
    with structlog.testing.capture_logs() as logs:
        text = await _text(source, feedback_enabled=False)

    assert "FEEDBACK" not in text
    assert "NOTIFICATIONS" in text
    assert not [log for log in logs if log.get("section") == "feedback"]


async def test_credmon_that_never_ran_says_so() -> None:
    class _NeverRan(_FakeSource):
        async def credmon_status(self) -> dict[str, Any] | None:
            return None

    assert "CREDMON\nlast sync: never\n" in await _text(_NeverRan())


async def test_top_users_are_left_out_unless_include_users_is_set() -> None:
    source = _FakeSource()
    text = await _text(source)

    assert "TOP USERS" not in text
    assert "alice" not in text
    assert source.named == []


async def test_top_users_name_the_five_busiest_by_display_name() -> None:
    source = _FakeSource()
    text = await _text(source, include_users=True)

    assert (
        "TOP USERS\n"
        "Alice Example: 43\n"
        "bob: 15\n"
        "carol: 2\n"
        "dave: 2\n"
        f"{_HOSTILE_NAME}: 1\n"
    ) in text
    assert source.named == ["alice", "bob", "carol", "dave", "eve"]


async def test_top_users_fall_back_to_subjects_when_names_fail() -> None:
    text = await _text(
        _FakeSource(failing=frozenset({"display_names"})), include_users=True
    )
    assert "TOP USERS\nalice: 43\nbob: 15\n" in text


async def test_the_html_report_escapes_every_value_and_has_no_active_content() -> None:
    report = await build_daily_report(
        _FakeSource(), _options(include_users=True), now=_NOW
    )
    html = render_html(report)

    assert _HOSTILE_NAME not in html
    assert "&lt;b&gt;Eve&lt;/b&gt; &amp; &lt;!channel&gt;" in html
    assert "<h2" in html
    assert "<table" in html
    for forbidden in ("<script", "<img", "<svg", "<style", "class=", "javascript:"):
        assert forbidden not in html.lower()
    # Only the fixed set of plain tags, each styled inline if at all.
    tags = set(re.findall(r"<([a-z0-9]+)", html))
    assert tags <= {"div", "h1", "h2", "h3", "p", "table", "tr", "th", "td"}


async def test_the_html_report_says_why_a_section_is_unavailable() -> None:
    report = await build_daily_report(
        _FakeSource(not_configured={"usage": "Not <b>available</b> & set X."}),
        _options(),
        now=_NOW,
    )
    assert re.search(
        r"Usage</h2>\s*<p[^>]*>Not &lt;b&gt;available&lt;/b&gt; &amp; set X\.</p>",
        render_html(report),
    )


def _channels(monkeypatch: pytest.MonkeyPatch) -> dict[str, NotificationChannelConfig]:
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_OPS", "https://hooks.example/x")
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_CHAT", "https://chat.example/x")
    monkeypatch.setenv("NOTIFICATION_MAILGUN_API_KEY_ADMINS_MAIL", "key-x")
    return {
        "ops": NotificationChannelConfig(name="ops", type="slack"),
        "chat": NotificationChannelConfig(name="chat", type="mattermost"),
        "admins-mail": NotificationChannelConfig.model_validate(
            {
                "name": "admins-mail",
                "type": "mailgun",
                "mailgun": {
                    "domain": "mg.example.org",
                    "from": "AF <noreply@mg.example.org>",
                    "to": ["admins@example.org"],
                },
            }
        ),
    }


async def test_one_message_per_channel_in_each_channel_type_s_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await build_daily_report(_FakeSource(), _options(), now=_NOW)
    channels = _channels(monkeypatch)

    slack, chat, mail = daily_report_messages(
        report, channels, ["ops", "chat", "admins-mail"]
    )

    text = render_text(report)
    assert mail.channel == "admins-mail"
    assert mail.text == text
    assert mail.subject == "Daily status report for mcp.example.org (2026-12-06)"
    assert mail.html == render_html(report)
    for message in (slack, chat):
        assert message.subject is None
        assert message.html is None
        assert message.blocks is None
        assert message.text.startswith("```\nDaily status report")
    assert {m.source for m in (slack, chat, mail)} == {"report.daily:2026-12-06"}


async def test_the_subject_keeps_one_line_whatever_the_host() -> None:
    options = DailyReportOptions(
        host="mcp.example.org\r\nBcc: x@example.org",
        version="1",
        sent_by="pod",
        include_users=False,
        credmon_enabled=False,
        feedback_enabled=False,
    )
    report = await build_daily_report(_FakeSource(), options, now=_NOW)
    assert report.subject == (
        "Daily status report for mcp.example.org Bcc: x@example.org (2026-12-06)"
    )
