"""Contract tests for ``UsageStore.outcomes`` -- the admin tool-outcome breakdown -- over every backend.

The same assertions run against the in-memory store and a REAL ephemeral
postgres (the session fixture in conftest.py), so the two implementations of
the grouping, the duration percentiles and the error ranking cannot drift
apart. Every timestamp is fixed, so the windows are deterministic.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

from af_mcp_broker.audit import AuditRecord
from af_mcp_broker.usage import (
    InMemoryUsageStore,
    UsageOutcomeQuery,
    UsageStore,
)
from af_mcp_broker.usage.postgres import PostgresUsageStore
from af_mcp_broker.usage.store import UNCLASSIFIED_ERROR_CLASS, USAGE_ERROR_MAX_CHARS

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

BASE = datetime(2026, 12, 10, 17, 0, tzinfo=UTC)


def _record(at: datetime, **overrides: Any) -> AuditRecord:
    fields: dict[str, Any] = {
        "subject": "sub-ada",
        "uid": 1000,
        "permission": "read_data",
        "target": "rucio",
        "action": "rucio_get_did",
        "action_type": "read",
        "args_summary": "",
        "timestamp": at.timestamp(),
        "request_id": "req-1",
        "mcp_service": "rucio",
        "outcome": "success",
        "duration_ms": 10.0,
    }
    fields.update(overrides)
    return AuditRecord(**fields)


def _error(at: datetime, **overrides: Any) -> AuditRecord:
    fields: dict[str, Any] = {
        "outcome": "error",
        "error_class": "backend_timeout",
        "error": "timed out after 30s",
    }
    fields.update(overrides)
    return _record(at, **fields)


@pytest.fixture(params=["memory", "postgres"])
async def store(
    request: pytest.FixtureRequest, postgres_dsn: str, postgres_pool: asyncpg.Pool
) -> AsyncIterator[UsageStore]:
    """A started, empty store of each backend.

    Both params take the postgres fixtures: an async fixture cannot fetch
    another async fixture on demand, and the session server is started once.
    """
    if request.param == "memory":
        yield InMemoryUsageStore()
        return
    s = PostgresUsageStore(postgres_pool)
    await s.start()
    conn = await asyncpg.connect(postgres_dsn)
    try:
        await conn.execute(
            "TRUNCATE af_mcp_usage_events, af_mcp_usage_daily, af_mcp_usage_daily_content CASCADE"
        )
    finally:
        await conn.close()
    yield s


def _query(**overrides: Any) -> UsageOutcomeQuery:
    fields: dict[str, Any] = {
        "since": BASE - timedelta(hours=1),
        "until": BASE + timedelta(hours=2),
    }
    fields.update(overrides)
    return UsageOutcomeQuery(**fields)


async def test_groups_by_method_with_counts_and_duration_percentiles(
    store: UsageStore,
) -> None:
    # rucio_get_did: durations 10, 20, 30, 40 (one error) from two subjects.
    for i, duration in enumerate([10.0, 20.0, 30.0]):
        await store.record(_record(BASE + timedelta(minutes=i), duration_ms=duration))
    await store.record(
        _error(BASE + timedelta(minutes=5), subject="sub-bob", duration_ms=40.0)
    )
    # A call with nothing measured counts, but is in no percentile.
    await store.record(
        _record(
            BASE + timedelta(minutes=6), action="rucio_list_files", duration_ms=None
        )
    )

    result = await store.outcomes(_query())

    by_key = {g.key: g for g in result.groups}
    did = by_key["rucio_get_did"]
    assert (did.calls, did.errors, did.subjects) == (4, 1, 2)
    # percentile_cont (linear interpolation) over [10, 20, 30, 40].
    assert did.p50_duration_ms == pytest.approx(25.0)
    assert did.p95_duration_ms == pytest.approx(38.5)
    assert did.max_duration_ms == pytest.approx(40.0)
    files = by_key["rucio_list_files"]
    assert (files.calls, files.errors, files.subjects) == (1, 0, 1)
    assert files.p50_duration_ms is None
    assert files.max_duration_ms is None
    # The group with the most errors comes first.
    assert [g.key for g in result.groups] == ["rucio_get_did", "rucio_list_files"]


async def test_window_is_half_open(store: UsageStore) -> None:
    await store.record(_record(BASE - timedelta(seconds=1)))
    await store.record(_record(BASE))
    await store.record(_record(BASE + timedelta(hours=1) - timedelta(seconds=1)))
    await store.record(_record(BASE + timedelta(hours=1)))

    result = await store.outcomes(_query(since=BASE, until=BASE + timedelta(hours=1)))

    assert [(g.key, g.calls) for g in result.groups] == [("rucio_get_did", 2)]


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({"service": "condor"}, {"condor_q": 1}),
        ({"method": "rucio_get_did"}, {"rucio_get_did": 2}),
        ({"subject": "sub-bob"}, {"rucio_get_did": 1, "condor_q": 1}),
    ],
)
async def test_filters_narrow_the_rows(
    store: UsageStore, filters: dict[str, str], expected: dict[str, int]
) -> None:
    await store.record(_record(BASE))
    await store.record(_record(BASE, subject="sub-bob"))
    await store.record(
        _record(BASE, subject="sub-bob", mcp_service="condor", action="condor_q")
    )

    result = await store.outcomes(_query(**filters))

    assert {g.key: g.calls for g in result.groups} == expected


@pytest.mark.parametrize(
    ("group_by", "expected"),
    [
        ("service", [("rucio", 2, 1), ("condor", 1, 0)]),
        ("subject", [("sub-ada", 2, 1), ("sub-bob", 1, 0)]),
        # Chronological, not by errors.
        (
            "hour",
            [("2026-12-10T17:00:00Z", 1, 0), ("2026-12-10T18:00:00Z", 2, 1)],
        ),
        # A success row has no error class: it groups under its outcome.
        ("error_class", [("backend_timeout", 1, 1), ("success", 2, 0)]),
    ],
)
async def test_group_by_dimensions(
    store: UsageStore, group_by: str, expected: list[tuple[str, int, int]]
) -> None:
    await store.record(_record(BASE + timedelta(minutes=10)))
    await store.record(_error(BASE + timedelta(minutes=70)))
    await store.record(
        _record(
            BASE + timedelta(minutes=80),
            subject="sub-bob",
            mcp_service="condor",
            action="condor_q",
        )
    )

    result = await store.outcomes(_query(group_by=group_by))

    assert [(g.key, g.calls, g.errors) for g in result.groups] == expected


async def test_an_error_recorded_without_a_class_groups_as_unclassified(
    store: UsageStore,
) -> None:
    await store.record(_error(BASE, error_class=None, error=None))
    await store.record(_record(BASE))

    result = await store.outcomes(_query(group_by="error_class"))

    assert [(g.key, g.errors) for g in result.groups] == [
        (UNCLASSIFIED_ERROR_CLASS, 1),
        ("success", 0),
    ]
    (top,) = result.top_errors
    assert (top.error_class, top.error, top.fingerprint) == (None, None, None)


async def test_top_errors_rank_identical_failures_and_respect_the_limit(
    store: UsageStore,
) -> None:
    for minute in range(3):
        await store.record(_error(BASE + timedelta(minutes=minute)))
    await store.record(_error(BASE + timedelta(minutes=9), subject="sub-bob"))
    await store.record(
        _error(
            BASE + timedelta(minutes=4),
            action="rucio_list_files",
            error_class="backend_error",
            error="DID not found",
        )
    )
    await store.record(
        _error(
            BASE + timedelta(minutes=5),
            action="rucio_list_content",
            error_class="backend_error",
            error="boom",
        )
    )
    await store.record(_record(BASE))

    result = await store.outcomes(_query(error_limit=2))

    first, second = result.top_errors
    assert (first.service, first.method, first.error_class, first.error) == (
        "rucio",
        "rucio_get_did",
        "backend_timeout",
        "timed out after 30s",
    )
    assert first.fingerprint == "timed out after <num>s"
    assert (first.calls, first.subjects) == (4, 2)
    assert first.first_seen == BASE
    assert first.last_seen == BASE + timedelta(minutes=9)
    # Ties on calls break by the most recent: "boom" (minute 5) before
    # "DID not found" (minute 4), which the limit drops.
    assert (second.method, second.error, second.calls) == (
        "rucio_list_content",
        "boom",
        1,
    )


async def test_top_errors_group_failures_by_fingerprint(store: UsageStore) -> None:
    oldest = _error(BASE, error="Event 1 not found")
    middle = _error(BASE + timedelta(minutes=1), error="Event 2 not found")
    newest = _error(
        BASE + timedelta(minutes=2), subject="sub-bob", error="Event 3 not found"
    )
    for record in (newest, oldest, middle):
        await store.record(record)
    # The same text from another tool is another failure.
    await store.record(
        _error(BASE, action="rucio_list_files", error="Event 4 not found")
    )

    result = await store.outcomes(_query())

    first, second = result.top_errors
    assert (first.method, first.fingerprint) == (
        "rucio_get_did",
        "Event <num> not found",
    )
    assert (first.calls, first.subjects) == (3, 2)
    assert (first.first_seen, first.last_seen) == (BASE, BASE + timedelta(minutes=2))
    # The example text and the sample audit_id are the most recent call's.
    assert (first.error, first.audit_id) == ("Event 3 not found", newest.audit_id)
    assert (second.method, second.calls, second.fingerprint) == (
        "rucio_list_files",
        1,
        "Event <num> not found",
    )


async def test_top_errors_say_whether_the_failure_recurs_from_the_window_before(
    store: UsageStore,
) -> None:
    # _query's window is [BASE - 1 h, BASE + 2 h); the window before it, of
    # the same length, is [BASE - 4 h, BASE - 1 h).
    await store.record(_error(BASE - timedelta(hours=4), error="Event 1 not found"))
    await store.record(_error(BASE, error="Event 2 not found"))
    # Seen before only outside the window before, or from another tool.
    await store.record(_error(BASE - timedelta(hours=5), error="disk full"))
    await store.record(_error(BASE, error="disk full"))
    await store.record(
        _error(BASE - timedelta(hours=2), action="rucio_list_files", error="quota hit")
    )
    await store.record(_error(BASE, error="quota hit"))

    result = await store.outcomes(_query())

    recurring = {e.error: e.recurring for e in result.top_errors}
    assert recurring == {
        "Event 2 not found": True,
        "disk full": False,
        "quota hit": False,
    }


async def test_the_window_before_is_narrowed_by_the_same_filters(
    store: UsageStore,
) -> None:
    await store.record(
        _error(BASE - timedelta(hours=2), subject="sub-bob", error="disk full")
    )
    await store.record(_error(BASE, error="disk full"))

    result = await store.outcomes(_query(subject="sub-ada"))

    (top,) = result.top_errors
    assert top.recurring is False


async def test_long_error_text_is_stored_truncated(store: UsageStore) -> None:
    await store.record(_error(BASE, error="x" * (USAGE_ERROR_MAX_CHARS + 100)))

    (top,) = (await store.outcomes(_query())).top_errors

    assert top.error == "x" * USAGE_ERROR_MAX_CHARS


async def test_get_event_carries_the_time_and_the_failure(store: UsageStore) -> None:
    record = _error(BASE)
    await store.record(record)

    event = await store.get_event(record.audit_id)

    assert event is not None
    assert event.ts == BASE
    assert event.error_class == "backend_timeout"
    assert event.error == "timed out after 30s"


async def test_an_empty_window_has_no_groups_and_no_errors(store: UsageStore) -> None:
    result = await store.outcomes(_query())

    assert result.groups == []
    assert result.top_errors == []
