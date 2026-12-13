"""The daily status report (issue #662): what the gateway did in the last 24 hours, for the facility's operators.

``build_daily_report`` asks a ``DailyReportSource`` for each section's data
and lays it out as sections of ``key: value`` fields and small tables; a
section whose data cannot be read says why, in a sentence that starts "Not
available", and the others still render. ``render_text`` and ``render_html`` turn the same sections into a
plain text body (an uppercase heading per section, in the spirit of REANA's
daily report) and a simple HTML body (headings and plain tables, inline
styles only, every value escaped). ``daily_report_messages`` makes one
outbox message per channel: every type gets the text, which chat types post
as one code block, and a ``mailgun`` channel also the subject and the HTML.

The report knows only counts, names of services and tools, and, with
``include_users``, the display names of the five most active users. It never
carries a report's text, a tool's arguments, or a credential. Its error
signatures are counts per service, tool and error class: never an error's
text, an audit id, or who made the call. It ends with a short prompt an
operator can hand to an agent connected to the gateway to investigate the
errors, with every tool name in it taken from ``service_registry``.
"""

from __future__ import annotations

import abc
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape as html_escape
from typing import TYPE_CHECKING, Any

import structlog

from af_mcp_broker.errors import BrokerError
from af_mcp_broker.notifications import header_line, render_preformatted
from af_mcp_broker.notifications.outbox import OutboxMessage
from af_mcp_broker.service_registry import (
    ADMIN_TOOL_OUTCOMES_TOOL_NAME,
    LIST_MCP_SERVERS_TOOL_NAME,
    REPORT_FEEDBACK_TOOL_NAME,
)
from af_mcp_broker.usage.store import UNCLASSIFIED_ERROR_CLASS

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
# What a section or field says when reading it raised anything other than
# ReportSourceUnavailableError; the log line carries the exception.
_FAILED = (
    "Not available: reading it failed; the report job's "
    "report.daily.section_failed log line says why."
)
# The credmon status record's per-kind counts the report shows, by key, with
# their labels.
_CREDMON_COUNTS = (
    ("stored", "stored"),
    ("not_linked", "not linked"),
    ("not_entitled", "not entitled"),
    ("removed", "removed"),
    ("failed", "failed"),
)


class ReportSourceUnavailableError(BrokerError):
    """A part of the report this deployment cannot serve; the message is the sentence the report shows instead, saying what to change."""


@dataclass(frozen=True)
class Unavailable:
    """A part of the report that could not be read, and the *reason* the report shows in its place."""

    reason: str


@dataclass(frozen=True)
class ServiceLine:
    """One backend service in the report: its *status* as the report's source sees it, and how many tools its ``exclude_tools`` turns off."""

    name: str
    status: str
    excluded_tools: int


@dataclass(frozen=True)
class ErrorSignature:
    """One error fingerprint of the window (``UsageStore.outcomes``'s top_errors): where it failed and how often, never its text, an audit id or who called.

    *error_class* is None for errors recorded without one; *users* is the
    distinct callers; *recurring* says whether it was also recorded in the
    24 hours before the window.
    """

    service: str
    method: str
    error_class: str | None
    errors: int
    users: int
    recurring: bool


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
class Paragraph:
    """A line of prose, rendered as it is."""

    text: str


@dataclass(frozen=True)
class Section:
    """One report section: its *items*, or why its data could not be read."""

    title: str
    items: tuple[Field | Table | Paragraph, ...] | Unavailable


@dataclass(frozen=True)
class DailyReport:
    """A rendered-ready report for the UTC *day*; *unavailable* names the sections that could not be read."""

    day: str
    subject: str
    window_end: datetime
    sections: tuple[Section, ...]

    @property
    def unavailable(self) -> tuple[str, ...]:
        return tuple(
            s.title.lower() for s in self.sections if isinstance(s.items, Unavailable)
        )


@dataclass(frozen=True)
class DailyReportOptions:
    """What the report says about itself: the gateway *host* its subject names, the broker *version*, the pod that *sent_by* it, and which optional sections it has."""

    host: str
    version: str
    sent_by: str
    include_users: bool
    credmon_enabled: bool
    feedback_enabled: bool


class DailyReportSource(abc.ABC):
    """Where the report's data comes from; each method may raise, which makes its part of the report unavailable: ``ReportSourceUnavailableError`` for a part the deployment cannot serve."""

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
    async def error_signatures(
        self, since: datetime, until: datetime, limit: int
    ) -> list[ErrorSignature]:
        """Return the *limit* most frequent error fingerprints recorded in ``[since, until)``, most errors first."""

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


async def _read[T](section: str, read: Callable[[], Awaitable[T]]) -> T | Unavailable:
    """Return what *read* returns, or (logged) why it could not be read."""
    try:
        return await read()
    except ReportSourceUnavailableError as exc:
        # The deployment's configuration, not a fault: the report says it.
        log.info("report.daily.section_unavailable", section=section, detail=str(exc))
        return Unavailable(str(exc))
    except Exception as exc:  # noqa: BLE001 -- one source failing must not stop the report
        log.warning(
            "report.daily.section_failed",
            section=section,
            exc_type=type(exc).__name__,
            error=str(exc),
        )
        return Unavailable(_FAILED)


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


def _gateway(
    options: DailyReportOptions, state: MaintenanceState | Unavailable
) -> Section:
    if isinstance(state, Unavailable):
        maintenance = state.reason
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


def _services(lines: list[ServiceLine] | Unavailable) -> Section:
    if isinstance(lines, Unavailable):
        return Section("Services", lines)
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


def _usage(
    calls: list[UsageCallCount] | Unavailable, active_7d: int | Unavailable
) -> Section:
    if isinstance(calls, Unavailable):
        return Section("Usage", calls)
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
                (
                    active_7d.reason
                    if isinstance(active_7d, Unavailable)
                    else str(active_7d)
                ),
            ),
            Table("busiest services", ("service", "calls"), _top(by_service)),
            Table("busiest tools", ("tool", "calls"), _top(by_method)),
            Table("errors by service", ("service", "errors"), _top(errors, None)),
        ),
    )


def _error_signatures(signatures: list[ErrorSignature] | Unavailable) -> Section:
    if isinstance(signatures, Unavailable):
        return Section("Top error signatures", signatures)
    return Section(
        "Top error signatures",
        (
            Table(
                "most frequent (24 h)",
                ("service", "tool", "error class", "errors", "users", "recurring"),
                tuple(
                    (
                        s.service,
                        s.method,
                        s.error_class or UNCLASSIFIED_ERROR_CLASS,
                        str(s.errors),
                        str(s.users),
                        "yes" if s.recurring else "no",
                    )
                    for s in signatures
                ),
            ),
        ),
    )


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def handoff_prompt(since: datetime, until: datetime) -> str:
    """Return the prompt that asks an agent connected to the gateway to investigate the errors of the window ``[since, until)``.

    The tool names come from ``service_registry``'s constants, so a renamed
    tool renames itself here; the parameters are ``af_admin_tool_outcomes``'s.
    """
    return (
        f"Using this MCP gateway, call {ADMIN_TOOL_OUTCOMES_TOOL_NAME} with "
        f"since={_iso(since)} and until={_iso(until)}, once with group_by=service "
        "and once with group_by=method, and read its top_errors: subjects tells "
        "one caller's mistake from a platform-wide failure and recurring tells "
        "a new failure from an old one. For each top error, call "
        f"{LIST_MCP_SERVERS_TOOL_NAME} for its service's status and report the "
        "error's fingerprint and sample audit_id, which an operator can find in "
        f"the broker log. Do not use {REPORT_FEEDBACK_TOOL_NAME}: it is for a "
        "user's own problem reports, not for this triage."
    )


async def _top_users(
    source: DailyReportSource, calls: list[UsageCallCount] | Unavailable
) -> Section:
    if isinstance(calls, Unavailable):
        return Section("Top users", calls)
    by_subject: Counter[str] = Counter()
    for row in calls:
        by_subject[row.subject] += row.calls
    top = _top(by_subject)
    names = await _read(
        "display_names", lambda: source.display_names([s for s, _ in top])
    )
    # The subject stands in for a user the directory does not name.
    known = {} if isinstance(names, Unavailable) else names
    named = tuple((known.get(subject, subject), calls) for subject, calls in top)
    return Section("Top users", (Table(None, ("user", "calls"), named),))


def _feedback(summary: FeedbackSummary | Unavailable, now: datetime) -> Section:
    if isinstance(summary, Unavailable):
        return Section("Feedback", summary)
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


def _credmon(boxed: tuple[dict[str, Any] | None] | Unavailable) -> Section:
    if isinstance(boxed, Unavailable):
        return Section("Credmon", boxed)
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


def _notifications(counts: OutboxCounts | Unavailable) -> Section:
    if isinstance(counts, Unavailable):
        return Section("Notifications", counts)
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
        _error_signatures(
            await _read(
                "error_signatures",
                lambda: source.error_signatures(since, now, _TOP),
            )
        ),
    ]
    if options.include_users:
        sections.append(await _top_users(source, calls))
    if options.feedback_enabled:
        sections.append(
            _feedback(
                await _read("feedback", lambda: source.feedback(since.timestamp())),
                now,
            )
        )
    if options.credmon_enabled:
        # None is a real answer here (no cycle has run yet), so the status
        # travels in a one-element tuple, apart from Unavailable.
        boxed = await _read("credmon", lambda: _boxed(source.credmon_status()))
        sections.append(_credmon(boxed))
    sections.append(
        _notifications(await _read("outbox", lambda: source.outbox(since.timestamp())))
    )
    sections.append(
        Section("Investigate with an agent", (Paragraph(handoff_prompt(since, now)),))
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
        if isinstance(section.items, Unavailable):
            lines.append(_one_line(section.items.reason))
            continue
        for item in section.items:
            if isinstance(item, Field):
                lines.append(f"{item.label}: {_one_line(item.value)}")
            elif isinstance(item, Paragraph):
                lines.append(_one_line(item.text))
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
        if isinstance(section.items, Unavailable):
            parts.append(
                f'<p style="color:#a00">{html_escape(section.items.reason)}</p>'
            )
            continue
        parts += [
            f"<p>{html_escape(item.text)}</p>"
            for item in section.items
            if isinstance(item, Paragraph)
        ]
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
