"""Per-user usage accounting store (observability roadmap PR C).

The broker itself is the metering system: the metering pipeline
(``metering.py``) hands every success/error tool-call ``AuditRecord``
to a ``UsageStore``, which accumulates per-(day, service, method, outcome)
aggregates that ``GET /v1/usage`` serves back to the calling user. Usage is
best-effort by the same contract as metering -- the audit log stays
authoritative.

``InMemoryUsageStore`` here is the dev/small-facility default -- lost on
restart; ``usage/postgres.py`` is the durable backend, selected by
``settings.usage_store_backend``. Module-level wiring (init/aclose/the
``record_usage`` helper) lives in the package ``__init__``, mirroring the
pipeline's own shape.
"""

from __future__ import annotations

import abc
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal, get_args

from af_mcp_broker.audit.measure import ContentMeasure
from af_mcp_broker.usage.fingerprint import error_fingerprint

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import date

    from af_mcp_broker.audit.logger import AuditRecord


@dataclass(frozen=True)
class UsageAggregate:
    """One subject's usage rolled up per (UTC day, service, method, outcome).

    ``duration_ms``/``result_bytes``/``result_tokens_est`` are sums over the
    aggregated calls; a record whose corresponding ``AuditRecord`` field was
    None (nothing was measured) contributes 0 to the sum but still counts in
    ``calls``.

    ``content`` is the same sums split per MCP content type (an open set: see
    ``audit/measure.py``). A call recorded without a breakdown (unmeasured, or
    written by a replica that predates the breakdown) is in the totals but in
    no ``content`` entry, so the entries can sum to less than the totals;
    they never sum to more.
    """

    day: date
    service: str
    # The method (MCP "tool") name -- Elwood vocabulary; matches the
    # postgres column.
    method: str
    outcome: str  # "success" | "error"
    calls: int
    duration_ms: float
    result_bytes: int
    result_tokens_est: int
    content: dict[str, ContentMeasure] = field(default_factory=dict)


@dataclass(frozen=True)
class SubjectActivity:
    """A subject with recorded usage and the latest moment it was seen.

    ``last_seen`` is the timestamp of the subject's latest call; for usage
    already folded into the daily rollup only the UTC day survives, so it is
    that day's midnight.
    """

    subject: str
    last_seen: datetime


@dataclass(frozen=True)
class UsageActivityCounts:
    """Platform-wide activity over a trailing window, with no per-subject data.

    ``active_subjects`` is the number of distinct subjects with at least one
    recorded call; ``calls_by_service`` is the recorded calls (success and
    error) per service; ``users_by_service`` is the distinct subjects per
    service (a subject using several services counts once in each, so the
    values can sum to more than ``active_subjects``). Services with no calls
    in the window are absent.
    """

    active_subjects: int
    calls_by_service: dict[str, int]
    users_by_service: dict[str, int]


@dataclass(frozen=True)
class UsageCallCount:
    """The calls one subject made to one method of one service with one outcome since a moment (``PostgresUsageStore.calls_since``)."""

    subject: str
    service: str
    method: str
    outcome: str  # "success" | "error"
    calls: int


@dataclass(frozen=True)
class UsageEvent:
    """One recorded tool call, as ``UsageStore.get_event`` returns it.

    Only what the usage record holds: no arguments and no result text.
    ``duration_ms`` is None when nothing was measured.
    """

    audit_id: str
    subject: str
    service: str
    # The method (MCP "tool") name, as in ``UsageAggregate``.
    method: str
    outcome: str  # "success" | "error"
    request_id: str
    duration_ms: float | None
    # As on ``AuditRecord``: None when not recorded.
    status_code: int | None = None
    upstream_status: int | None = None
    backend_version: str | None = None
    # When the call was made (the audit record's timestamp, in UTC).
    ts: datetime | None = None
    # Why an error call failed: the audit record's ``error_class`` and its
    # ``error`` truncated to ``USAGE_ERROR_MAX_CHARS``. None on a success, and
    # on rows recorded before the usage store kept them.
    error_class: str | None = None
    error: str | None = None


# The longest ``error`` text a usage row keeps. The audit log keeps the whole
# message; the usage row keeps enough to group and recognise a failure after
# the log lines are gone, at a bounded cost per row.
USAGE_ERROR_MAX_CHARS = 500


def stored_error(record: AuditRecord) -> str | None:
    """Return the ``error`` text a usage row keeps for *record*, truncated to ``USAGE_ERROR_MAX_CHARS``."""
    return None if record.error is None else record.error[:USAGE_ERROR_MAX_CHARS]


# The dimensions ``UsageStore.outcomes`` can group calls by. "hour" is the
# UTC hour the call was made in; "error_class" is the failure's class,
# "success" for a success, or UNCLASSIFIED_ERROR_CLASS for an error recorded
# without a class.
OutcomeGroupBy = Literal["service", "method", "subject", "hour", "error_class"]
OUTCOME_GROUP_BYS: tuple[str, ...] = get_args(OutcomeGroupBy)

# The "error_class" group key of an error recorded without a class: rows
# written before the usage store kept one. No error class has this name.
UNCLASSIFIED_ERROR_CLASS = "unclassified"

# The key of an "hour" group: the start of the UTC hour, ISO 8601.
HOUR_KEY_FORMAT = "%Y-%m-%dT%H:00:00Z"


@dataclass(frozen=True)
class UsageOutcomeQuery:
    """Which calls ``UsageStore.outcomes`` reads and how it groups them.

    The window is half-open, ``since <= ts < until``. ``service``,
    ``method`` and ``subject`` each narrow it to an exact match when set.
    ``error_limit`` caps ``UsageOutcomes.top_errors``.
    """

    since: datetime
    until: datetime
    group_by: OutcomeGroupBy = "method"
    service: str | None = None
    method: str | None = None
    subject: str | None = None
    error_limit: int = 20

    def __post_init__(self) -> None:
        # The postgres backend turns group_by into SQL through a fixed table,
        # so an unknown value must never get that far.
        if self.group_by not in OUTCOME_GROUP_BYS:
            msg = f"group_by must be one of {OUTCOME_GROUP_BYS}, not {self.group_by!r}"
            raise ValueError(msg)

    @property
    def earlier_since(self) -> datetime:
        """The start of the window of equal length that ends at ``since``, which ``UsageErrorGroup.recurring`` looks back over."""
        return self.since - (self.until - self.since)


@dataclass(frozen=True)
class UsageOutcomeGroup:
    """The calls of one group in ``UsageOutcomes.groups``.

    ``subjects`` is the distinct callers. The duration figures are over the
    calls that measured one (``percentile_cont``, as postgres computes it);
    all three are None when none did.
    """

    key: str
    calls: int
    errors: int
    subjects: int
    p50_duration_ms: float | None
    p95_duration_ms: float | None
    max_duration_ms: float | None


@dataclass(frozen=True)
class UsageErrorGroup:
    """Failures sharing service, method, error class and error fingerprint (``usage/fingerprint.py``).

    ``error`` is the most recent call's (truncated) text, and ``audit_id``
    that call's id, so its log lines are one search away. ``fingerprint``
    and ``error`` are None for errors recorded without a text. ``recurring``
    says whether a failure with the same service, method, error class and
    fingerprint was recorded in the window of equal length before the
    query's (``UsageOutcomeQuery.earlier_since``).
    """

    service: str
    method: str
    error_class: str | None
    fingerprint: str | None
    error: str | None
    calls: int
    subjects: int
    first_seen: datetime
    last_seen: datetime
    audit_id: str
    recurring: bool


@dataclass(frozen=True)
class UsageErrorText:
    """Error calls sharing service, method, error class and identical (truncated) text, as a backend reads them before ``rank_error_groups`` merges them by fingerprint.

    ``subjects`` is the distinct callers themselves, not their count, so
    merging texts counts a caller once. ``audit_id`` is the most recent
    call's (latest ``ts``, ties by the larger id).
    """

    service: str
    method: str
    error_class: str | None
    error: str | None
    calls: int
    subjects: frozenset[str]
    first_seen: datetime
    last_seen: datetime
    audit_id: str


# A failure as recurrence compares it: service, method, error class and text
# (the fingerprint, once rank_error_groups has computed it).
ErrorKey = tuple[str, str, str | None, str | None]


@dataclass(frozen=True)
class UsageOutcomes:
    """``UsageStore.outcomes``'s answer.

    ``groups`` is ordered by most errors, then most calls, then key, except
    for "hour", which is chronological. ``top_errors`` is the most frequent
    failures by fingerprint, most calls first, ties most recent first.
    """

    groups: list[UsageOutcomeGroup]
    top_errors: list[UsageErrorGroup]


def percentile_cont(values: list[float], fraction: float) -> float | None:
    """Return the *fraction* percentile of *values* by linear interpolation, as postgres's ``percentile_cont``; None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    # Position on a 0..n-1 scale, interpolated between its two neighbours.
    position = fraction * (len(ordered) - 1)
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def order_outcome_groups(
    groups: list[UsageOutcomeGroup], group_by: OutcomeGroupBy
) -> list[UsageOutcomeGroup]:
    """Sort *groups* into ``UsageOutcomes.groups`` order for *group_by*."""
    if group_by == "hour":
        return sorted(groups, key=lambda g: g.key)
    return sorted(groups, key=lambda g: (-g.errors, -g.calls, g.key))


def _fingerprint(error: str | None) -> str | None:
    return None if error is None else error_fingerprint(error)


def rank_error_groups(
    texts: Iterable[UsageErrorText], earlier: Iterable[ErrorKey], limit: int
) -> list[UsageErrorGroup]:
    """Merge *texts* by fingerprint into ``UsageOutcomes.top_errors``: at most *limit*, most calls first, ties most recent first.

    *earlier* is the (service, method, error class, error text) of every
    error in the window before the query's; a group is ``recurring`` when
    one of them has its fingerprint. Every backend calls this on what it
    read, so the fingerprinting, the merge and the ranking are one code
    path for all of them.
    """
    seen_before = {(s, m, c, _fingerprint(e)) for s, m, c, e in earlier}
    merged: dict[ErrorKey, list[UsageErrorText]] = {}
    for text in texts:
        key = (text.service, text.method, text.error_class, _fingerprint(text.error))
        merged.setdefault(key, []).append(text)
    groups = []
    for key, members in merged.items():
        latest = max(members, key=lambda t: (t.last_seen, t.audit_id))
        groups.append(
            UsageErrorGroup(
                service=latest.service,
                method=latest.method,
                error_class=latest.error_class,
                fingerprint=key[3],
                error=latest.error,
                calls=sum(t.calls for t in members),
                subjects=len(frozenset().union(*(t.subjects for t in members))),
                first_seen=min(t.first_seen for t in members),
                last_seen=latest.last_seen,
                audit_id=latest.audit_id,
                recurring=key in seen_before,
            )
        )
    groups.sort(key=lambda g: (-g.calls, -g.last_seen.timestamp(), g.audit_id))
    return groups[:limit]


class UsageStore(abc.ABC):
    """Where per-user usage aggregates live.

    Implementations must tolerate redelivery of the same record: the
    metering contract is best-effort, so a caller may hand over a record it
    is not certain was stored. ``AuditRecord.audit_id`` is the idempotency
    key.
    """

    @abc.abstractmethod
    async def start(self) -> None:
        """Acquire whatever the backend needs (connections, schema)."""

    @abc.abstractmethod
    async def aclose(self) -> None:
        """Release the backend's resources."""

    @abc.abstractmethod
    async def record(self, record: AuditRecord) -> None:
        """Account one tool-call audit record (``mcp_service`` set)."""

    async def record_many(self, records: list[AuditRecord]) -> None:
        """Account a batch of tool-call audit records.

        Backends with a cheaper bulk write override this (see
        ``PostgresUsageStore``); the default is one ``record`` per record.
        Redelivery tolerance applies across and within batches alike.
        """
        for record in records:
            await self.record(record)

    @abc.abstractmethod
    async def get_event(self, audit_id: str) -> UsageEvent | None:
        """Return the call recorded under *audit_id*, or None when none is.

        A call outlives retention only in the daily rollup, which keeps no
        ids, so an old call is not found. The caller scopes the result: an
        event of any subject is returned.
        """

    @abc.abstractmethod
    async def outcomes(self, query: UsageOutcomeQuery) -> UsageOutcomes:
        """Return every subject's calls in *query*'s window, grouped, with the most frequent failures by fingerprint.

        Reads per-call rows only: calls already folded into the daily
        rollup (older than the retention window) are not in the answer, nor,
        for the in-memory store, calls past its bound on recent calls. The
        caller scopes access: every subject's calls are read.
        """

    @abc.abstractmethod
    async def query(self, subject: str, days: int) -> list[UsageAggregate]:
        """Return aggregates for *subject* over the trailing *days* UTC calendar days, today inclusive."""

    @abc.abstractmethod
    async def list_subject_activity(self, days: int) -> list[SubjectActivity]:
        """Return each subject with usage in the trailing *days*-day window and when it was last seen, most recently seen first.

        Backs the admin user search, whose population is the people the
        platform has seen. One row per subject however many calls it made,
        so the result is bounded by the number of distinct users.
        """

    @abc.abstractmethod
    async def count_activity(self, days: int) -> UsageActivityCounts:
        """Return the distinct active subjects and calls per service over the trailing *days*-day window.

        Backs the admin usage summary: aggregate counts only, so the answer
        carries no subject and its size does not grow with the user count.
        """

    @abc.abstractmethod
    async def first_activity_day(self) -> date | None:
        """Return the earliest UTC day with a recorded call, or None when there is none.

        Reads every record the store still holds, including usage already
        folded into a daily rollup.
        """


def add_content(
    total: ContentMeasure | None, measure: ContentMeasure
) -> ContentMeasure:
    """*total* (None for a first sight of the type) plus *measure*."""
    if total is None:
        return measure
    return ContentMeasure(
        blocks=total.blocks + measure.blocks,
        bytes=total.bytes + measure.bytes,
        tokens_est=total.tokens_est + measure.tokens_est,
    )


def window_start(days: int) -> date:
    """First UTC calendar day inside a trailing *days*-day window.

    Shared by both backends so "trailing N days" means the same thing
    regardless of where the data lives: N calendar days, today (UTC)
    inclusive -- days=1 is just today.
    """
    return datetime.now(tz=UTC).date() - timedelta(days=days - 1)


_NEVER_SEEN = datetime.min.replace(tzinfo=UTC)

# How many recent calls ``InMemoryUsageStore.get_event`` can resolve.
DEFAULT_MAX_EVENTS = 10_000


@dataclass
class _Counters:
    """Mutable accumulator behind one InMemoryUsageStore key."""

    calls: int = 0
    duration_ms: float = 0.0
    result_bytes: int = 0
    result_tokens_est: int = 0
    content: dict[str, ContentMeasure] = field(default_factory=dict)
    last_seen: datetime = _NEVER_SEEN


def _outcome_key(event: UsageEvent, ts: datetime, group_by: OutcomeGroupBy) -> str:
    """*event*'s (made at *ts*) group under *group_by*, as the postgres backend's ``_OUTCOME_KEYS`` computes it."""
    if group_by == "hour":
        return ts.astimezone(UTC).strftime(HOUR_KEY_FORMAT)
    if group_by == "error_class":
        if event.error_class is not None:
            return event.error_class
        return UNCLASSIFIED_ERROR_CLASS if event.outcome == "error" else event.outcome
    return {"service": event.service, "method": event.method, "subject": event.subject}[
        group_by
    ]


def _outcome_group(key: str, members: list[UsageEvent]) -> UsageOutcomeGroup:
    durations = [e.duration_ms for e in members if e.duration_ms is not None]
    return UsageOutcomeGroup(
        key=key,
        calls=len(members),
        errors=sum(1 for e in members if e.outcome == "error"),
        subjects=len({e.subject for e in members}),
        p50_duration_ms=percentile_cont(durations, 0.5),
        p95_duration_ms=percentile_cont(durations, 0.95),
        max_duration_ms=max(durations, default=None),
    )


class InMemoryUsageStore(UsageStore):
    """Dict-of-counters usage store -- lost on restart.

    This is the dev/small-facility default: single-replica, no persistence,
    a broker restart zeroes everyone's usage view (the audit log, which is
    authoritative, is unaffected). Facilities that want durable usage select
    the postgres backend instead.
    """

    def __init__(self, max_events: int = DEFAULT_MAX_EVENTS) -> None:
        # The most recent calls by audit_id, oldest first, for get_event. The
        # counters below keep no per-call data, so this bound is what keeps
        # memory independent of call volume.
        self._events: OrderedDict[str, UsageEvent] = OrderedDict()
        self._max_events = max_events
        # (subject, day, service, method, outcome) -> counters. Aggregating at
        # write time (rather than keeping raw events) bounds memory by the
        # number of distinct keys, not the call volume.
        self._counters: dict[tuple[str, date, str, str, str], _Counters] = {}

    async def start(self) -> None:
        """Nothing to acquire."""

    async def aclose(self) -> None:
        """Nothing to release."""

    async def record(self, record: AuditRecord) -> None:
        if record.mcp_service is None:
            # Defensive: only tool-call records are usage (the pipeline-side
            # helper already filters these out before they get here).
            return
        if record.audit_id not in self._events:
            self._events[record.audit_id] = UsageEvent(
                audit_id=record.audit_id,
                subject=record.subject,
                service=record.mcp_service,
                method=record.action,
                outcome=record.outcome,
                request_id=record.request_id,
                duration_ms=record.duration_ms,
                status_code=record.status_code,
                upstream_status=record.upstream_status,
                backend_version=record.backend_version,
                ts=datetime.fromtimestamp(record.timestamp, tz=UTC),
                error_class=record.error_class,
                error=stored_error(record),
            )
            if len(self._events) > self._max_events:
                self._events.popitem(last=False)
        day = datetime.fromtimestamp(record.timestamp, tz=UTC).date()
        key = (
            record.subject,
            day,
            record.mcp_service,
            record.action,
            record.outcome,
        )
        counters = self._counters.setdefault(key, _Counters())
        counters.calls += 1
        counters.last_seen = max(
            counters.last_seen, datetime.fromtimestamp(record.timestamp, tz=UTC)
        )
        # None means "nothing measured" -- counts as a call, adds nothing.
        counters.duration_ms += record.duration_ms or 0.0
        counters.result_bytes += record.result_bytes or 0
        counters.result_tokens_est += record.result_tokens_est or 0
        for content_type, measure in (record.result_content or {}).items():
            counters.content[content_type] = add_content(
                counters.content.get(content_type), measure
            )

    async def get_event(self, audit_id: str) -> UsageEvent | None:
        return self._events.get(audit_id)

    def _timed(
        self, query: UsageOutcomeQuery, since: datetime, until: datetime
    ) -> list[tuple[datetime, UsageEvent]]:
        """Return the (ts, event) pairs in ``[since, until)`` that *query*'s filters match; every event this store records has a ts."""
        return [
            (e.ts, e)
            for e in self._events.values()
            if e.ts is not None
            and since <= e.ts < until
            and query.service in (None, e.service)
            and query.method in (None, e.method)
            and query.subject in (None, e.subject)
        ]

    async def outcomes(self, query: UsageOutcomeQuery) -> UsageOutcomes:
        timed = self._timed(query, query.since, query.until)
        by_key: dict[str, list[UsageEvent]] = {}
        for ts, event in timed:
            key = _outcome_key(event, ts, query.group_by)
            by_key.setdefault(key, []).append(event)
        groups = [_outcome_group(key, members) for key, members in by_key.items()]
        failures: dict[ErrorKey, list[tuple[datetime, UsageEvent]]] = {}
        for ts, event in timed:
            if event.outcome == "error":
                failure = (event.service, event.method, event.error_class, event.error)
                failures.setdefault(failure, []).append((ts, event))
        texts = []
        for (service, method, error_class, error), calls in failures.items():
            latest_ts, latest = max(calls, key=lambda c: (c[0], c[1].audit_id))
            texts.append(
                UsageErrorText(
                    service=service,
                    method=method,
                    error_class=error_class,
                    error=error,
                    calls=len(calls),
                    subjects=frozenset(e.subject for _, e in calls),
                    first_seen=min(ts for ts, _ in calls),
                    last_seen=latest_ts,
                    audit_id=latest.audit_id,
                )
            )
        earlier = {
            (e.service, e.method, e.error_class, e.error)
            for _, e in self._timed(query, query.earlier_since, query.since)
            if e.outcome == "error"
        }
        return UsageOutcomes(
            groups=order_outcome_groups(groups, query.group_by),
            top_errors=rank_error_groups(texts, earlier, query.error_limit),
        )

    async def query(self, subject: str, days: int) -> list[UsageAggregate]:
        start = window_start(days)
        return [
            UsageAggregate(
                day=day,
                service=service,
                method=method,
                outcome=outcome,
                calls=c.calls,
                duration_ms=c.duration_ms,
                result_bytes=c.result_bytes,
                result_tokens_est=c.result_tokens_est,
                content=dict(c.content),
            )
            for (sub, day, service, method, outcome), c in sorted(
                self._counters.items()
            )
            if sub == subject and day >= start
        ]

    async def list_subject_activity(self, days: int) -> list[SubjectActivity]:
        start = window_start(days)
        last_seen: dict[str, datetime] = {}
        for (sub, day, _s, _m, _o), counters in self._counters.items():
            if day < start:
                continue
            if sub not in last_seen or counters.last_seen > last_seen[sub]:
                last_seen[sub] = counters.last_seen
        return [
            SubjectActivity(subject=sub, last_seen=seen)
            for sub, seen in sorted(
                last_seen.items(), key=lambda item: item[1], reverse=True
            )
        ]

    async def count_activity(self, days: int) -> UsageActivityCounts:
        start = window_start(days)
        subjects: set[str] = set()
        calls: dict[str, int] = {}
        service_subjects: dict[str, set[str]] = {}
        for (sub, day, service, _m, _o), counters in self._counters.items():
            if day < start:
                continue
            subjects.add(sub)
            calls[service] = calls.get(service, 0) + counters.calls
            service_subjects.setdefault(service, set()).add(sub)
        return UsageActivityCounts(
            active_subjects=len(subjects),
            calls_by_service=dict(sorted(calls.items())),
            users_by_service={
                service: len(subs) for service, subs in sorted(service_subjects.items())
            },
        )

    async def first_activity_day(self) -> date | None:
        return min((day for (_sub, day, *_rest) in self._counters), default=None)
