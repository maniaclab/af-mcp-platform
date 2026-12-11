"""Tests for ``usage/`` -- the per-user usage accounting store (PR C).

The store consumes the same ``AuditRecord``s the metering pipeline writes
(metering is best-effort; audit records are authoritative) and answers one
question: per-(day, service, tool, outcome) aggregates for one subject over
a trailing window. These tests cover the in-memory backend and the
module-level wiring (``init_usage_store``/``record_usage``); the postgres
backend has its own suite against a real ephemeral server in
``test_usage_postgres.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import structlog
import structlog.testing
from prometheus_client import REGISTRY

from af_mcp_broker import usage
from af_mcp_broker.audit import AuditRecord
from af_mcp_broker.audit.measure import ContentMeasure
from af_mcp_broker.usage import (
    InMemoryUsageStore,
    UsageActivityCounts,
    UsageEvent,
    UsageOutcomeQuery,
    UsageStore,
    record_usage,
    record_usage_batch,
)
from af_mcp_broker.usage.store import percentile_cont


def _sample(name: str) -> float:
    return REGISTRY.get_sample_value(name) or 0.0


def _record(**overrides: Any) -> AuditRecord:
    fields: dict[str, Any] = {
        "subject": "sub-abc",
        "uid": 1000,
        "permission": "read_data",
        "target": "rucio",
        "action": "rucio_list_dids",
        "action_type": "read",
        "args_summary": "scope=...",
        "timestamp": datetime.now(tz=UTC).timestamp(),
        "request_id": "req-1",
        "mcp_service": "rucio",
        "outcome": "success",
        "duration_ms": 10.0,
        "result_bytes": 100,
        "result_tokens_est": 25,
    }
    fields.update(overrides)
    return AuditRecord(**fields)


# ---------------------------------------------------------------------------
# InMemoryUsageStore
# ---------------------------------------------------------------------------


def test_in_memory_store_satisfies_the_abc() -> None:
    assert issubclass(InMemoryUsageStore, UsageStore)
    assert isinstance(InMemoryUsageStore(), UsageStore)


async def test_record_and_query_round_trip() -> None:
    store = InMemoryUsageStore()
    await store.start()

    await store.record(_record())
    await store.record(_record(duration_ms=5.0, result_bytes=50, result_tokens_est=5))
    (agg,) = await store.query("sub-abc", days=30)

    assert agg.service == "rucio"
    assert agg.method == "rucio_list_dids"
    assert agg.outcome == "success"
    assert agg.day == datetime.now(tz=UTC).date()
    assert agg.calls == 2
    assert agg.duration_ms == pytest.approx(15.0)
    assert agg.result_bytes == 150
    assert agg.result_tokens_est == 30
    await store.aclose()


async def test_content_breakdown_accumulates_per_content_type() -> None:
    store = InMemoryUsageStore()
    await store.record(
        _record(
            result_content={
                "text": ContentMeasure(blocks=1, bytes=29, tokens_est=14),
                "image": ContentMeasure(blocks=1, bytes=100, tokens_est=414),
            }
        )
    )
    await store.record(
        _record(
            result_content={"image": ContentMeasure(blocks=2, bytes=50, tokens_est=86)}
        )
    )
    # No breakdown (unmeasured, or a record that predates the breakdown).
    await store.record(_record(result_content=None))

    (agg,) = await store.query("sub-abc", days=30)

    assert agg.calls == 3
    assert agg.content == {
        "text": ContentMeasure(blocks=1, bytes=29, tokens_est=14),
        "image": ContentMeasure(blocks=3, bytes=150, tokens_est=500),
    }


async def test_unmeasured_records_count_calls_but_contribute_zero_sums() -> None:
    """A record whose duration/bytes/tokens are None (nothing was measured)
    still counts as a call -- the sums just don't grow."""
    store = InMemoryUsageStore()
    await store.record(_record())
    await store.record(
        _record(duration_ms=None, result_bytes=None, result_tokens_est=None)
    )

    (agg,) = await store.query("sub-abc", days=30)
    assert agg.calls == 2
    assert agg.duration_ms == pytest.approx(10.0)
    assert agg.result_bytes == 100
    assert agg.result_tokens_est == 25


async def test_aggregates_split_by_service_method_and_outcome() -> None:
    store = InMemoryUsageStore()
    await store.record(_record())
    await store.record(_record(mcp_service="ami", action="ami_list_datasets"))
    await store.record(_record(outcome="error"))

    aggs = await store.query("sub-abc", days=30)
    keys = {(a.service, a.method, a.outcome) for a in aggs}
    assert keys == {
        ("rucio", "rucio_list_dids", "success"),
        ("ami", "ami_list_datasets", "success"),
        ("rucio", "rucio_list_dids", "error"),
    }


async def test_query_is_scoped_to_the_subject() -> None:
    store = InMemoryUsageStore()
    await store.record(_record())
    await store.record(_record(subject="sub-other"))

    aggs = await store.query("sub-abc", days=30)
    assert sum(a.calls for a in aggs) == 1


async def test_query_excludes_records_outside_the_trailing_window() -> None:
    """The window is *days* trailing UTC calendar days, today inclusive --
    a record 40 days old must not show up in a 30-day query but must in a
    365-day one."""
    store = InMemoryUsageStore()
    old_ts = (datetime.now(tz=UTC) - timedelta(days=40)).timestamp()
    await store.record(_record(timestamp=old_ts, request_id="old"))
    await store.record(_record(request_id="recent"))

    aggs = await store.query("sub-abc", days=30)
    assert sum(a.calls for a in aggs) == 1
    aggs_year = await store.query("sub-abc", days=365)
    assert sum(a.calls for a in aggs_year) == 2


async def test_list_subject_activity_orders_by_most_recent_call() -> None:
    store = InMemoryUsageStore()
    now = datetime.now(tz=UTC).timestamp()
    await store.record(_record(subject="older", timestamp=now - 3600))
    await store.record(_record(subject="newest", timestamp=now))
    await store.record(_record(subject="older", timestamp=now - 7200))

    activity = await store.list_subject_activity(days=30)

    assert [a.subject for a in activity] == ["newest", "older"]
    assert activity[1].last_seen == datetime.fromtimestamp(now - 3600, tz=UTC)


async def test_list_subject_activity_excludes_outside_window() -> None:
    store = InMemoryUsageStore()
    old_ts = (datetime.now(tz=UTC) - timedelta(days=90)).timestamp()
    await store.record(_record(subject="stale", timestamp=old_ts))

    assert await store.list_subject_activity(days=30) == []


async def test_count_activity_counts_distinct_subjects_and_calls_per_service() -> None:
    store = InMemoryUsageStore()
    now = datetime.now(tz=UTC)
    await store.record(_record(subject="alice"))
    await store.record(_record(subject="alice", outcome="error"))
    await store.record(_record(subject="bob", mcp_service="condor"))
    await store.record(
        _record(
            subject="bob",
            mcp_service="condor",
            timestamp=(now - timedelta(days=2)).timestamp(),
        )
    )

    counts = await store.count_activity(days=7)

    assert counts == UsageActivityCounts(
        active_subjects=2,
        calls_by_service={"condor": 2, "rucio": 2},
        users_by_service={"condor": 1, "rucio": 1},
    )


async def test_count_activity_excludes_outside_window() -> None:
    store = InMemoryUsageStore()
    now = datetime.now(tz=UTC)
    await store.record(_record(subject="recent"))
    await store.record(
        _record(subject="stale", timestamp=(now - timedelta(days=40)).timestamp())
    )

    assert await store.count_activity(days=30) == UsageActivityCounts(
        active_subjects=1,
        calls_by_service={"rucio": 1},
        users_by_service={"rucio": 1},
    )
    assert (await store.count_activity(days=90)).active_subjects == 2


async def test_count_activity_counts_a_subject_once_per_service() -> None:
    store = InMemoryUsageStore()
    for subject in ("alice", "bob"):
        await store.record(_record(subject=subject, action="rucio_a"))
        await store.record(_record(subject=subject, action="rucio_b"))
    await store.record(_record(subject="alice", mcp_service="condor"))

    counts = await store.count_activity(days=7)

    assert counts.calls_by_service == {"condor": 1, "rucio": 4}
    assert counts.users_by_service == {"condor": 1, "rucio": 2}


async def test_first_activity_day_is_the_earliest_recorded_day() -> None:
    store = InMemoryUsageStore()
    now = datetime.now(tz=UTC)
    await store.record(_record())
    old = now - timedelta(days=40)
    await store.record(_record(timestamp=old.timestamp()))

    assert await store.first_activity_day() == old.date()


async def test_first_activity_day_of_an_empty_store_is_none() -> None:
    assert await InMemoryUsageStore().first_activity_day() is None


async def test_count_activity_of_an_empty_store_is_zero() -> None:
    assert await InMemoryUsageStore().count_activity(days=7) == UsageActivityCounts(
        active_subjects=0, calls_by_service={}, users_by_service={}
    )


# ---------------------------------------------------------------------------
# record_usage/record_usage_batch account into the store they are handed.
# ---------------------------------------------------------------------------


async def test_record_usage_feeds_only_the_store_it_is_given() -> None:
    store, other = InMemoryUsageStore(), InMemoryUsageStore()
    await record_usage(store, _record())
    assert await other.query("sub-abc", days=30) == []
    (agg,) = await store.query("sub-abc", days=30)
    assert agg.calls == 1


async def test_record_usage_feeds_the_given_store() -> None:
    store = InMemoryUsageStore()
    await record_usage(store, _record())
    (agg,) = await store.query("sub-abc", days=30)
    assert agg.calls == 1


@pytest.mark.parametrize("outcome", ["denied", "unmapped"])
async def test_record_usage_skips_non_usage_outcomes(outcome: str) -> None:
    """Denied/unmapped calls are security events, not usage -- they live in
    the audit log only."""
    store = InMemoryUsageStore()
    await record_usage(store, _record(outcome=outcome))
    assert await store.query("sub-abc", days=30) == []


async def test_record_usage_skips_records_without_an_mcp_service() -> None:
    """Only tool-call records (mcp_service set) are usage."""
    store = InMemoryUsageStore()
    await record_usage(store, _record(mcp_service=None))
    assert await store.query("sub-abc", days=30) == []


async def test_record_usage_counts_error_outcomes() -> None:
    store = InMemoryUsageStore()
    await record_usage(store, _record(outcome="error"))
    (agg,) = await store.query("sub-abc", days=30)
    assert agg.outcome == "error"


async def test_record_usage_swallows_store_failures_and_counts_them() -> None:
    """A failing store must never propagate into the audit write or the
    tool call -- the failure is logged and counted on the existing
    metering-worker error counter."""

    class _ExplodingStore(InMemoryUsageStore):
        async def record(self, record: AuditRecord) -> None:
            raise RuntimeError("usage store down")

    before = _sample("af_mcp_metering_worker_errors_total")
    await record_usage(_ExplodingStore(), _record())  # must not raise
    assert _sample("af_mcp_metering_worker_errors_total") == before + 1


async def test_in_memory_record_many_accounts_every_record() -> None:
    store = InMemoryUsageStore()
    await store.record_many([_record(), _record(audit_id="other", result_bytes=1)])

    (agg,) = await store.query("sub-abc", days=30)
    assert agg.calls == 2
    assert agg.result_bytes == 101


async def test_record_usage_batch_writes_through_record_many() -> None:
    store = InMemoryUsageStore()

    await record_usage_batch(store, [_record(), _record(audit_id="other")])

    (agg,) = await store.query("sub-abc", days=30)
    assert agg.calls == 2


async def test_record_usage_batch_failure_is_logged_and_counts_every_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed batch never raises into the worker; usage is best-effort. The
    failure is logged with the audit_ids (so rows can be rebuilt from the
    authoritative audit log) and counted once per row, as a failed single
    insert is."""

    class _ExplodingStore(InMemoryUsageStore):
        async def record_many(self, records: list[AuditRecord]) -> None:
            raise RuntimeError("usage store down")

    # A fresh logger, so capture_logs sees the event whatever structlog
    # configuration an earlier test left pinned on the module's logger.
    monkeypatch.setattr(usage, "logger", structlog.get_logger(usage.__name__))
    before = _sample("af_mcp_metering_worker_errors_total")
    batch = [_record(audit_id="a"), _record(audit_id="b"), _record(audit_id="c")]
    with structlog.testing.capture_logs() as logs:
        await record_usage_batch(_ExplodingStore(), batch)  # must not raise

    assert _sample("af_mcp_metering_worker_errors_total") == before + 3
    (event,) = logs
    assert event["event"] == "usage.record_batch_failed"
    assert event["error"] == "usage store down"
    assert event["audit_ids"] == ["a", "b", "c"]
    assert event["batch_size"] == 3


# ---------------------------------------------------------------------------
# get_event: the per-call lookup by audit_id
# ---------------------------------------------------------------------------


async def test_get_event_returns_the_recorded_call() -> None:
    store = InMemoryUsageStore()
    at = datetime(2026, 12, 10, 17, 25, tzinfo=UTC)
    await store.record(
        _record(
            audit_id="a-1",
            outcome="error",
            duration_ms=12.5,
            request_id="req-9",
            timestamp=at.timestamp(),
        )
    )

    assert await store.get_event("a-1") == UsageEvent(
        audit_id="a-1",
        subject="sub-abc",
        service="rucio",
        method="rucio_list_dids",
        outcome="error",
        request_id="req-9",
        duration_ms=12.5,
        ts=at,
    )


async def test_get_event_of_an_unknown_audit_id_is_none() -> None:
    assert await InMemoryUsageStore().get_event("never-recorded") is None


async def test_get_event_keeps_a_bounded_number_of_calls() -> None:
    store = InMemoryUsageStore(max_events=2)
    for audit_id in ("a-1", "a-2", "a-3"):
        await store.record(_record(audit_id=audit_id))

    assert await store.get_event("a-1") is None
    assert await store.get_event("a-2") is not None
    assert await store.get_event("a-3") is not None


async def test_get_event_returns_the_call_status_fields() -> None:
    store = InMemoryUsageStore()
    await store.record(
        _record(
            audit_id="a-1",
            outcome="error",
            status_code=None,
            upstream_status=503,
            backend_version="1.4.2",
        )
    )

    event = await store.get_event("a-1")

    assert event is not None
    assert (event.status_code, event.upstream_status, event.backend_version) == (
        None,
        503,
        "1.4.2",
    )


# ---------------------------------------------------------------------------
# Outcome breakdown helpers (the backend contract is test_usage_outcomes.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "fraction", "expected"),
    [
        ([10.0, 20.0, 30.0, 40.0], 0.5, 25.0),
        ([10.0, 20.0, 30.0, 40.0], 0.95, 38.5),
        ([7.0], 0.95, 7.0),
        ([], 0.5, None),
    ],
)
def test_percentile_cont_interpolates_like_postgres(
    values: list[float], fraction: float, expected: float | None
) -> None:
    assert percentile_cont(values, fraction) == (
        None if expected is None else pytest.approx(expected)
    )


async def test_outcomes_read_only_the_calls_the_store_still_holds() -> None:
    """The in-memory store answers from its bounded recent calls, like get_event."""
    store = InMemoryUsageStore(max_events=2)
    now = datetime.now(tz=UTC)
    for audit_id in ("a-1", "a-2", "a-3"):
        await store.record(_record(audit_id=audit_id, timestamp=now.timestamp()))

    result = await store.outcomes(
        UsageOutcomeQuery(
            since=now - timedelta(hours=1), until=now + timedelta(hours=1)
        )
    )

    assert [g.calls for g in result.groups] == [2]


def test_outcome_query_rejects_an_unknown_group_by() -> None:
    now = datetime.now(tz=UTC)
    with pytest.raises(ValueError, match="group_by"):
        UsageOutcomeQuery(since=now, until=now, group_by="token")  # type: ignore[arg-type]
