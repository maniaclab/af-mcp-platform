"""The daily status report (issue #662): what the gateway did in the last 24 hours, for the facility's operators.

``build_daily_report`` asks a ``DailyReportSource`` for each section's data
and lays it out as sections of ``key: value`` fields and small tables; a
section whose data cannot be read says "unavailable" and the others still
render. ``render_text`` and ``render_html`` turn the same sections into a
plain text body (an uppercase heading per section, in the spirit of REANA's
daily report) and a simple HTML body (headings and plain tables, inline
styles only, every value escaped). ``daily_report_messages`` makes one
outbox message per channel: every type gets the text, which chat types post
as one code block, and a ``mailgun`` channel also the subject and the HTML.

The report knows only counts, names of services and tools, and, with
``include_users``, the display names of the five most active users. It never
carries a report's text, a tool's arguments, or a credential.
"""

from __future__ import annotations

import abc
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape as html_escape
from typing import TYPE_CHECKING, Any

import structlog

from af_mcp_broker.notifications import header_line, render_preformatted
from af_mcp_broker.notifications.outbox import OutboxMessage

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping

    from af_mcp_broker.config import NotificationChannelConfig
    from af_mcp_broker.feedback.models import FeedbackSummary
    from af_mcp_broker.maintenance import MaintenanceState
    from af_mcp_broker.notifications.outbox import OutboxCounts
    from af_mcp_broker.usage import UsageCallCount

log = structlog.get_logger(__name__)

# The outbox ``source`` of a day's report; with the channel it is the key
# that makes a second run on the same UTC day send nothing.
SOURCE_PREFIX = "report.daily"
WINDOW = timedelta(hours=24)
_TOP = 5
_UNAVAILABLE = "unavailable"
# The credmon status record's per-kind counts the report shows, by key, with
# their labels.
_CREDMON_COUNTS = (
    ("stored", "stored"),
    ("not_linked", "not linked"),
    ("not_entitled", "not entitled"),
    ("removed", "removed"),
    ("failed", "failed"),
)


@dataclass(frozen=True)
class ServiceLine:
    """One backend service in the report: its *status* as the report's source sees it, and how many tools its ``exclude_tools`` turns off."""

    name: str
    status: str
    excluded_tools: int


@dataclass(frozen=True)
class Field:
    """One ``label: value`` line."""

    label: str
    value: str


@dataclass(frozen=True)
class Table:
    """A table under *label*, or under the section's own heading when *label* is None; the first column names each row."""

    label: str | None
    columns: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class Section:
    """One report section; *items* is None when its data could not be read."""

    title: str
    items: tuple[Field | Table, ...] | None


@dataclass(frozen=True)
class DailyReport:
    """A rendered-ready report for the UTC *day*; *unavailable* names the sections that could not be read."""

    day: str
    subject: str
    window_end: datetime
    sections: tuple[Section, ...]

    @property
    def unavailable(self) -> tuple[str, ...]:
        return tuple(s.title.lower() for s in self.sections if s.items is None)


@dataclass(frozen=True)
class DailyReportOptions:
    """What the report says about itself: the gateway *host* its subject names, the broker *version*, the pod that *sent_by* it, and which optional sections it has."""

    host: str
    version: str
    sent_by: str
    include_users: bool
    credmon_enabled: bool


class DailyReportSource(abc.ABC):
    """Where the report's data comes from; each method may raise, which makes its part of the report "unavailable"."""

    @abc.abstractmethod
    async def maintenance(self) -> MaintenanceState:
        """Return the maintenance-mode flag every replica reads."""

    @abc.abstractmethod
    async def services(self) -> list[ServiceLine]:
        """Return the backend services, in registry order."""

    @abc.abstractmethod
    async def usage_calls(self, since: datetime) -> list[UsageCallCount]:
        """Return the tool calls recorded since *since*, per subject, service, method and outcome."""

    @abc.abstractmethod
    async def active_users_7d(self) -> int:
        """Return the distinct subjects with a recorded call in the trailing 7 UTC days."""

    @abc.abstractmethod
    async def display_names(self, subjects: Collection[str]) -> dict[str, str]:
        """Return the display name of each of *subjects* the directory knows."""

    @abc.abstractmethod
    async def feedback(self, since: float) -> FeedbackSummary:
        """Return the feedback inbox's counts, new reports counted since *since*."""

    @abc.abstractmethod
    async def credmon_status(self) -> dict[str, Any] | None:
        """Return the credmon storer's last status record, or None when no cycle has run."""

    @abc.abstractmethod
    async def outbox(self, since: float) -> OutboxCounts:
        """Return the notification outbox's counts since *since*."""


async def _read[T](section: str, read: Callable[[], Awaitable[T]]) -> T | None:
    """Return what *read* returns, or None (logged) when it raises."""
    try:
        return await read()
    except Exception as exc:  # noqa: BLE001 -- one source failing must not stop the report
        log.warning(
            "report.daily.section_failed",
            section=section,
            exc_type=type(exc).__name__,
            error=str(exc),
        )
        return None


async def _boxed[T](value: Awaitable[T]) -> tuple[T]:
    return (await value,)


def _when(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")


def _age(seconds: float) -> str:
    minutes = int(seconds // 60)
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h"
    return f"{minutes} min"


def _top(counts: Counter[str], n: int | None = _TOP) -> tuple[tuple[str, str], ...]:
    """Return the *n* largest of *counts* (all when None), largest first, ties by name."""
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return tuple((name, str(count)) for name, count in ranked[:n])


def _gateway(options: DailyReportOptions, state: MaintenanceState | None) -> Section:
    if state is None:
        maintenance = _UNAVAILABLE
    elif state.enabled:
        maintenance = f"on ({state.reason})" if state.reason else "on"
    else:
        maintenance = "off"
    return Section(
        "Gateway",
        (
            Field("version", options.version),
            Field("sent by", options.sent_by),
            Field("maintenance mode", maintenance),
        ),
    )


def _services(lines: list[ServiceLine] | None) -> Section:
    if lines is None:
        return Section("Services", None)
    return Section(
        "Services",
        (
            Table(
                None,
                ("service", "status", "excluded tools"),
                tuple(
                    (line.name, line.status, str(line.excluded_tools)) for line in lines
                ),
            ),
        ),
    )


def _usage(calls: list[UsageCallCount] | None, active_7d: int | None) -> Section:
    if calls is None:
        return Section("Usage", None)
    by_outcome: Counter[str] = Counter()
    by_service: Counter[str] = Counter()
    by_method: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    for row in calls:
        by_outcome[row.outcome] += row.calls
        by_service[row.service] += row.calls
        by_method[row.method] += row.calls
        if row.outcome == "error":
            errors[row.service] += row.calls
    return Section(
        "Usage",
        (
            Field("tool calls", str(by_outcome.total())),
            Table("calls by outcome", ("outcome", "calls"), _top(by_outcome, None)),
            Field("active users (24 h)", str(len({row.subject for row in calls}))),
            Field(
                "active users (7 d)",
                _UNAVAILABLE if active_7d is None else str(active_7d),
            ),
            Table("busiest services", ("service", "calls"), _top(by_service)),
            Table("busiest tools", ("tool", "calls"), _top(by_method)),
            Table("errors by service", ("service", "errors"), _top(errors, None)),
        ),
    )


async def _top_users(
    source: DailyReportSource, calls: list[UsageCallCount] | None
) -> Section:
    if calls is None:
        return Section("Top users", None)
    by_subject: Counter[str] = Counter()
    for row in calls:
        by_subject[row.subject] += row.calls
    top = _top(by_subject)
    names = await _read(
        "display_names", lambda: source.display_names([s for s, _ in top])
    )
    # The subject stands in for a user the directory does not name.
    named = tuple(
        ((names or {}).get(subject, subject), calls) for subject, calls in top
    )
    return Section("Top users", (Table(None, ("user", "calls"), named),))


def _feedback(summary: FeedbackSummary | None, now: datetime) -> Section:
    if summary is None:
        return Section("Feedback", None)
    oldest = (
        "none"
        if summary.oldest_open_at is None
        else _age(now.timestamp() - summary.oldest_open_at)
    )
    return Section(
        "Feedback",
        (
            Field("new reports (24 h)", str(summary.new)),
            Field("open reports", str(summary.open)),
            Field("oldest open report", oldest),
            Table(
                "new reports by category",
                ("category", "reports"),
                _top(Counter(summary.new_by_category), None),
            ),
        ),
    )


def _credmon(boxed: tuple[dict[str, Any] | None] | None) -> Section:
    if boxed is None:
        return Section("Credmon", None)
    [status] = boxed
    if status is None:
        return Section("Credmon", (Field("last sync", "never"),))
    last_success = status.get("last_success_at")
    kinds = sorted({kind for key, _ in _CREDMON_COUNTS for kind in status.get(key, {})})
    return Section(
        "Credmon",
        (
            Field(
                "last sync",
                f"{_when(float(status['finished_at']))} ({status['outcome']})",
            ),
            Field(
                "last success",
                "never" if last_success is None else _when(float(last_success)),
            ),
            Table(
                "credentials by kind",
                ("kind", *(label for _, label in _CREDMON_COUNTS)),
                tuple(
                    (
                        kind,
                        *(
                            str(status.get(key, {}).get(kind, 0))
                            for key, _ in _CREDMON_COUNTS
                        ),
                    )
                    for kind in kinds
                ),
            ),
        ),
    )


def _notifications(counts: OutboxCounts | None) -> Section:
    if counts is None:
        return Section("Notifications", None)
    return Section(
        "Notifications",
        (
            Field("delivered (24 h)", str(counts.delivered)),
            Field("abandoned (24 h)", str(counts.abandoned)),
            Field("waiting", str(counts.pending)),
        ),
    )


async def build_daily_report(
    source: DailyReportSource, options: DailyReportOptions, *, now: datetime
) -> DailyReport:
    """Gather the report for the 24 hours before *now* (timezone-aware) from *source*."""
    since = now - WINDOW
    calls = await _read("usage", lambda: source.usage_calls(since))
    sections = [
        _gateway(options, await _read("maintenance", source.maintenance)),
        _services(await _read("services", source.services)),
        _usage(calls, await _read("active_users_7d", source.active_users_7d)),
    ]
    if options.include_users:
        sections.append(await _top_users(source, calls))
    sections.append(
        _feedback(
            await _read("feedback", lambda: source.feedback(since.timestamp())), now
        )
    )
    if options.credmon_enabled:
        # None is a real answer here (no cycle has run yet), so the status
        # travels in a one-element tuple and a failure is the missing tuple.
        boxed = await _read("credmon", lambda: _boxed(source.credmon_status()))
        sections.append(_credmon(boxed))
    sections.append(
        _notifications(await _read("outbox", lambda: source.outbox(since.timestamp())))
    )
    day = now.astimezone(UTC).date().isoformat()
    return DailyReport(
        day=day,
        subject=header_line(f"Daily status report for {options.host} ({day})"),
        window_end=now,
        sections=tuple(sections),
    )


def _one_line(value: str) -> str:
    return " ".join(value.splitlines())


def _text_table(table: Table) -> list[str]:
    if table.label is not None and not table.rows:
        return [f"{table.label}: none"]
    lines = [] if table.label is None else [f"{table.label}:"]
    indent = "" if table.label is None else "  "
    for name, *values in table.rows:
        if len(values) == 1:
            rest = values[0]
        else:
            # A status column needs no label: "rucio: up, excluded tools 2".
            rest = ", ".join(
                value if column == "status" else f"{column} {value}"
                for column, value in zip(table.columns[1:], values, strict=True)
            )
        lines.append(f"{indent}{_one_line(name)}: {_one_line(rest)}")
    return lines


def render_text(report: DailyReport) -> str:
    """Return *report* as a plain text body: an uppercase heading per section and ``key: value`` lines."""
    lines = [
        report.subject,
        f"Covers the 24 hours to {report.window_end.strftime('%Y-%m-%d %H:%M UTC')}.",
    ]
    for section in report.sections:
        lines += ["", section.title.upper()]
        if section.items is None:
            lines.append(_UNAVAILABLE)
            continue
        for item in section.items:
            if isinstance(item, Field):
                lines.append(f"{item.label}: {_one_line(item.value)}")
            else:
                lines += _text_table(item)
    return "\n".join(lines) + "\n"


_CELL = "padding:2px 12px 2px 0;text-align:left;vertical-align:top"
_TH = f"{_CELL};font-weight:bold"


def _html_rows(rows: Iterable[tuple[str, ...]], *, header: bool = False) -> str:
    style = _TH if header else _CELL
    tag = "th" if header else "td"
    return "".join(
        "<tr>"
        + "".join(f'<{tag} style="{style}">{html_escape(cell)}</{tag}>' for cell in row)
        + "</tr>"
        for row in rows
    )


def _html_table(rows: str) -> str:
    return f'<table style="border-collapse:collapse;margin:0 0 8px 0">{rows}</table>'


def render_html(report: DailyReport) -> str:
    """Return *report* as a simple HTML body: headings and plain tables, inline styles only, every value escaped."""
    parts = [
        '<div style="font-family:sans-serif;font-size:14px;color:#222">',
        f'<h1 style="font-size:18px">{html_escape(report.subject)}</h1>',
        "<p>Covers the 24 hours to "
        f"{html_escape(report.window_end.strftime('%Y-%m-%d %H:%M UTC'))}.</p>",
    ]
    for section in report.sections:
        parts.append(
            '<h2 style="font-size:16px;margin:16px 0 4px 0">'
            f"{html_escape(section.title)}</h2>"
        )
        if section.items is None:
            parts.append(f'<p style="color:#a00">{_UNAVAILABLE}</p>')
            continue
        fields = [item for item in section.items if isinstance(item, Field)]
        if fields:
            parts.append(
                _html_table(
                    "".join(
                        f'<tr><th style="{_TH}">{html_escape(f.label)}</th>'
                        f'<td style="{_CELL}">{html_escape(f.value)}</td></tr>'
                        for f in fields
                    )
                )
            )
        for table in (item for item in section.items if isinstance(item, Table)):
            if table.label is not None:
                parts.append(
                    '<h3 style="font-size:14px;margin:8px 0 2px 0">'
                    f"{html_escape(table.label)}</h3>"
                )
            if table.rows:
                parts.append(
                    _html_table(
                        _html_rows([table.columns], header=True)
                        + _html_rows(table.rows)
                    )
                )
            else:
                parts.append("<p>none</p>")
    parts.append("</div>")
    return "\n".join(parts)


def daily_report_messages(
    report: DailyReport,
    channels: Mapping[str, NotificationChannelConfig],
    channel_names: Iterable[str],
) -> list[OutboxMessage]:
    """Return one outbox message per name in *channel_names*, in its channel type's form; boot validation guarantees every name is defined."""
    text = render_text(report)
    html = render_html(report)
    source = f"{SOURCE_PREFIX}:{report.day}"
    messages = []
    for name in channel_names:
        channel_type = channels[name].type
        mail = channel_type == "mailgun"
        messages.append(
            OutboxMessage(
                channel=name,
                source=source,
                text=render_preformatted(channel_type, text),
                subject=report.subject if mail else None,
                html=html if mail else None,
            )
        )
    return messages
