"""Tests for ``CredmonSyncService`` -- one credmon cycle at a time (docs/credmon.md).

The credmon-sync CronJob runs a ``timer`` cycle and ``POST
/v1/admin/credmon/sync`` a ``manual`` one; both need the short per-cycle
lease, so they never overlap. Whoever runs the cycle writes the status
record and every outcome is counted in Prometheus. Each broker replica only
reads the status record, every ``poll_seconds``, to publish the last
success, so a stalled sync is visible without reading logs.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from conftest import InMemoryCredmonSyncState
from prometheus_client import REGISTRY

from af_mcp_broker.credmon.storer import SyncReport
from af_mcp_broker.credmon.sync import CredmonSyncService

_INTERVAL = 4 * 3600.0


def _sample(name: str, labels: dict[str, str] | None = None) -> float:
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


class _FakeStorer:
    def __init__(
        self, report: SyncReport | None = None, error: Exception | None = None
    ) -> None:
        self.calls = 0
        self.report = report
        self.error = error

    async def run_once(self) -> SyncReport:
        self.calls += 1
        if self.error is not None:
            raise self.error
        assert self.report is not None
        return self.report


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _report(**kwargs: Any) -> SyncReport:
    report = SyncReport(started_at=1000.0, finished_at=1002.0)
    for key, value in kwargs.items():
        setattr(report, key, value)
    return report


def _service(
    storer: _FakeStorer,
    state: InMemoryCredmonSyncState,
    clock: _Clock,
    holder: str = "pod-a",
) -> CredmonSyncService:
    return CredmonSyncService(
        storer=storer,  # type: ignore[arg-type]
        state=state,
        holder=holder,
        interval_seconds=_INTERVAL,
        lease_ttl_seconds=600.0,
        poll_seconds=60.0,
        clock=clock,
    )


async def test_a_scheduled_run_runs_a_cycle_and_records_status() -> None:
    state = InMemoryCredmonSyncState()
    storer = _FakeStorer(_report(stored={"krb5": 3}))
    service = _service(storer, state, _Clock(1000.0))

    status = await service.run("timer")

    assert storer.calls == 1
    assert status is not None
    recorded = await state.read_status()
    assert recorded is not None
    assert recorded["outcome"] == "success"
    assert recorded["trigger"] == "timer"
    assert recorded["holder"] == "pod-a"
    assert recorded["stored"] == {"krb5": 3}
    assert recorded["last_success_at"] == 1002.0


async def test_a_scheduled_run_does_not_wait_out_the_interval() -> None:
    """The CronJob's schedule decides when a cycle runs, not the status record."""
    state = InMemoryCredmonSyncState()
    storer = _FakeStorer(_report())
    clock = _Clock(1000.0)
    service = _service(storer, state, clock)
    await service.run("timer")

    clock.now = 1000.0 + _INTERVAL / 2
    assert await service.run("timer") is not None
    assert storer.calls == 2


async def test_cycle_is_skipped_while_another_run_holds_the_lease() -> None:
    state = InMemoryCredmonSyncState()
    await state.try_acquire_lease("pod-b", ttl_seconds=600.0, now=1000.0)
    storer = _FakeStorer(_report())
    before = _sample(
        "af_mcp_credmon_sync_runs_total",
        {"outcome": "skipped_lease", "trigger": "timer"},
    )
    service = _service(storer, state, _Clock(1000.0))

    assert await service.run("timer") is None
    assert storer.calls == 0
    assert (
        _sample(
            "af_mcp_credmon_sync_runs_total",
            {"outcome": "skipped_lease", "trigger": "timer"},
        )
        == before + 1
    )


async def test_manual_run_records_its_trigger() -> None:
    state = InMemoryCredmonSyncState()
    storer = _FakeStorer(_report())
    clock = _Clock(1000.0)
    service = _service(storer, state, clock)
    await service.run("timer")

    clock.now = 1100.0
    status = await service.run("manual")

    assert storer.calls == 2
    assert status is not None
    assert status["trigger"] == "manual"


async def test_partial_failure_counts_as_partial_but_updates_last_success() -> None:
    """A few users failing (e.g. one rejected store) is not a stalled loop --
    it must not page the stale-success alert, but it must be visible."""
    state = InMemoryCredmonSyncState()
    storer = _FakeStorer(
        _report(stored={"krb5": 2}, failed={"krb5": 1}, errors=["krb5: store failed"])
    )
    service = _service(storer, state, _Clock(1000.0))

    status = await service.run("timer")

    assert status is not None
    assert status["outcome"] == "partial"
    assert status["errors"] == ["krb5: store failed"]
    assert status["last_success_at"] == 1002.0
    assert _sample("af_mcp_credmon_sync_last_success_timestamp_seconds") == 1002.0


async def test_cycle_exception_is_recorded_as_failed_and_keeps_last_success() -> None:
    state = InMemoryCredmonSyncState()
    clock = _Clock(1000.0)
    await _service(_FakeStorer(_report()), state, clock).run("timer")

    clock.now = 1002.0 + _INTERVAL
    failing = _FakeStorer(error=RuntimeError("vault list failed"))
    before = _sample(
        "af_mcp_credmon_sync_runs_total", {"outcome": "failed", "trigger": "timer"}
    )

    status = await _service(failing, state, clock).run("timer")

    assert status is not None
    assert status["outcome"] == "failed"
    assert "vault list failed" in status["errors"][0]
    # A failed cycle never moves last_success_at forward.
    assert status["last_success_at"] == 1002.0
    assert (
        _sample(
            "af_mcp_credmon_sync_runs_total", {"outcome": "failed", "trigger": "timer"}
        )
        == before + 1
    )


async def test_errors_in_status_are_capped() -> None:
    state = InMemoryCredmonSyncState()
    storer = _FakeStorer(
        _report(failed={"krb5": 50}, errors=[f"krb5: e{i}" for i in range(50)])
    )
    service = _service(storer, state, _Clock(1000.0))

    status = await service.run("timer")

    assert status is not None
    assert len(status["errors"]) == 20
    assert status["errors_truncated"] == 30


async def test_per_kind_outcomes_are_counted() -> None:
    labels = {"kind": "x509", "outcome": "stored"}
    before = _sample("af_mcp_credmon_sync_credentials_total", labels)
    state = InMemoryCredmonSyncState()
    service = _service(_FakeStorer(_report(stored={"x509": 4})), state, _Clock(1000.0))

    await service.run("timer")

    assert _sample("af_mcp_credmon_sync_credentials_total", labels) == before + 4


async def test_removed_credentials_are_counted_and_recorded() -> None:
    labels = {"kind": "krb5", "outcome": "removed"}
    before = _sample("af_mcp_credmon_sync_credentials_total", labels)
    state = InMemoryCredmonSyncState()
    service = _service(_FakeStorer(_report(removed={"krb5": 2})), state, _Clock(1000.0))

    status = await service.run("timer")

    assert status is not None
    assert status["removed"] == {"krb5": 2}
    assert _sample("af_mcp_credmon_sync_credentials_total", labels) == before + 2


async def test_not_entitled_users_are_counted_and_recorded() -> None:
    labels = {"kind": "krb5", "outcome": "not_entitled"}
    before = _sample("af_mcp_credmon_sync_credentials_total", labels)
    state = InMemoryCredmonSyncState()
    service = _service(
        _FakeStorer(_report(not_entitled={"krb5": 3})), state, _Clock(1000.0)
    )

    status = await service.run("timer")

    assert status is not None
    assert status["not_entitled"] == {"krb5": 3}
    assert _sample("af_mcp_credmon_sync_credentials_total", labels) == before + 3


async def test_failed_cycle_status_has_empty_removed_and_not_entitled_counts() -> None:
    state = InMemoryCredmonSyncState()
    failing = _FakeStorer(error=RuntimeError("vault list failed"))

    status = await _service(failing, state, _Clock(1000.0)).run("timer")

    assert status is not None
    assert status["removed"] == {}
    assert status["not_entitled"] == {}


@pytest.mark.parametrize("trigger", ["timer", "manual"])
async def test_duration_is_observed(trigger: str) -> None:
    before = _sample("af_mcp_credmon_sync_duration_seconds_count")
    state = InMemoryCredmonSyncState()
    service = _service(_FakeStorer(_report()), state, _Clock(1000.0))

    if trigger == "timer":
        await service.run("timer")
    else:
        await service.run("manual")

    assert _sample("af_mcp_credmon_sync_duration_seconds_count") == before + 1


class _FlakyState(InMemoryCredmonSyncState):
    """Raises on the first status read, then reads normally."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    async def read_status(self) -> dict[str, Any] | None:
        self.reads += 1
        if self.reads == 1:
            raise RuntimeError("vault unavailable (test)")
        return await super().read_status()


async def test_status_publisher_survives_storage_errors_and_never_runs_a_cycle() -> (
    None
):
    """start() keeps publishing even when the state store raises, and stop()
    cancels cleanly -- a dead task would leave the gauge stale. The replicas
    never run a cycle on their own: the credmon-sync CronJob does."""
    state = _FlakyState()
    await state.write_status(
        {"finished_at": 7000.0, "last_success_at": 6990.0, "outcome": "success"}
    )
    storer = _FakeStorer(_report())
    service = CredmonSyncService(
        storer=storer,  # type: ignore[arg-type]
        state=state,
        holder="pod-a",
        interval_seconds=_INTERVAL,
        lease_ttl_seconds=600.0,
        poll_seconds=0.01,
    )

    service.start()
    for _ in range(200):
        if state.reads >= 2:
            break
        await asyncio.sleep(0.01)
    await service.stop()

    assert state.reads >= 2
    assert storer.calls == 0
    assert _sample("af_mcp_credmon_sync_last_success_timestamp_seconds") == 6990.0


async def test_publish_status_publishes_the_shared_last_success() -> None:
    """The cycle runs in the CronJob's pod, which Prometheus does not scrape;
    every replica must report the shared last success, or a stale-sync alert
    on max() across replicas would fire although the job keeps succeeding."""
    state = InMemoryCredmonSyncState()
    await state.write_status(
        {"finished_at": 5000.0, "last_success_at": 4990.0, "outcome": "success"}
    )
    credmon_sync_gauge = "af_mcp_credmon_sync_last_success_timestamp_seconds"
    storer = _FakeStorer(_report())
    service = _service(storer, state, _Clock(5100.0), holder="pod-z")

    await service.publish_status()

    assert _sample(credmon_sync_gauge) == 4990.0
    assert storer.calls == 0


async def test_publish_status_publishes_the_last_cycle_s_counts() -> None:
    """The per-kind outcomes of the job's cycles reach Prometheus through every replica, which reads them from the status record."""
    state = InMemoryCredmonSyncState()
    await state.write_status(
        {
            "finished_at": 5000.0,
            "last_success_at": 5000.0,
            "outcome": "partial",
            "stored": {"krb5": 4, "x509": 2},
            "failed": {"krb5": 1},
            "not_linked": {"x509": 7},
            "skipped_no_posix": {"krb5": 3},
            "not_entitled": {},
            "removed": {"x509": 1},
        }
    )
    service = _service(_FakeStorer(_report()), state, _Clock(5100.0))

    await service.publish_status()

    gauge = "af_mcp_credmon_sync_last_cycle_users"
    assert _sample(gauge, {"kind": "krb5", "outcome": "stored"}) == 4.0
    assert _sample(gauge, {"kind": "x509", "outcome": "stored"}) == 2.0
    assert _sample(gauge, {"kind": "krb5", "outcome": "failed"}) == 1.0
    assert _sample(gauge, {"kind": "x509", "outcome": "not_linked"}) == 7.0
    assert _sample(gauge, {"kind": "krb5", "outcome": "no_posix"}) == 3.0
    assert _sample(gauge, {"kind": "x509", "outcome": "removed"}) == 1.0

    # A kind the next cycle no longer reports drops out instead of keeping
    # its old count.
    await state.write_status(
        {"finished_at": 6000.0, "last_success_at": 6000.0, "stored": {"x509": 5}}
    )
    await service.publish_status()

    assert _sample(gauge, {"kind": "x509", "outcome": "stored"}) == 5.0
    assert (
        REGISTRY.get_sample_value(gauge, {"kind": "krb5", "outcome": "stored"}) is None
    )


async def test_background_loop_waits_one_poll_before_first_read() -> None:
    """A freshly started broker must not touch Vault at the instant of
    boot -- the first status read comes one poll interval later."""

    class _CountingState(InMemoryCredmonSyncState):
        def __init__(self) -> None:
            super().__init__()
            self.reads = 0

        async def read_status(self) -> dict[str, Any] | None:
            self.reads += 1
            return await super().read_status()

    state = _CountingState()
    service = CredmonSyncService(
        storer=_FakeStorer(_report()),  # type: ignore[arg-type]
        state=state,
        holder="pod-a",
        interval_seconds=_INTERVAL,
        lease_ttl_seconds=600.0,
        poll_seconds=60.0,
    )

    service.start()
    await asyncio.sleep(0.05)
    await service.stop()

    assert state.reads == 0


async def test_lease_is_released_when_a_cycle_finishes() -> None:
    """A finished cycle (here the scheduled job's) must not block a manual
    run for the rest of the lease TTL ("already running" while nothing
    runs)."""
    state = InMemoryCredmonSyncState()
    clock = _Clock(1000.0)
    await _service(_FakeStorer(_report()), state, clock, holder="pod-a").run("timer")

    clock.now = 1010.0
    status = await _service(_FakeStorer(_report()), state, clock, holder="pod-b").run(
        "manual"
    )

    assert status is not None
    assert status["holder"] == "pod-b"


async def test_lease_is_released_when_a_cycle_raises() -> None:
    state = InMemoryCredmonSyncState()
    clock = _Clock(1000.0)
    failing = _FakeStorer(error=RuntimeError("vault list failed"))
    await _service(failing, state, clock, holder="pod-a").run("timer")

    clock.now = 1010.0
    assert await _service(_FakeStorer(_report()), state, clock, holder="pod-b").run(
        "manual"
    )


async def test_cycle_that_stored_nothing_but_failed_is_failed() -> None:
    """Every store rejected (e.g. credd refusing them all) is a broken credmon,
    not a partial success: it must not advance last_success_at, or the
    stale-sync alert would never fire."""
    state = InMemoryCredmonSyncState()
    await state.write_status(
        {"finished_at": 1.0, "last_success_at": 500.0, "outcome": "success"}
    )
    labels = {"outcome": "failed", "trigger": "timer"}
    before = _sample("af_mcp_credmon_sync_runs_total", labels)
    storer = _FakeStorer(
        _report(
            stored={"x509": 0, "krb5": 0},
            failed={"x509": 6, "krb5": 7},
            errors=["krb5: store failed for kratsg: credd code 8"],
        )
    )
    service = _service(storer, state, _Clock(1.0 + _INTERVAL + 1))

    status = await service.run("timer")

    assert status is not None
    assert status["outcome"] == "failed"
    assert status["last_success_at"] == 500.0
    assert status["failed"] == {"x509": 6, "krb5": 7}
    assert _sample("af_mcp_credmon_sync_runs_total", labels) == before + 1
