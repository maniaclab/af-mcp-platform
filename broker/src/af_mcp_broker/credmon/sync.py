"""Run one ``CredmonStorer`` cycle at a time and make the outcome visible.

Two callers run a cycle: the credmon-sync CronJob (``af-mcp-broker credmon
sync``, wiring/credmon_job.py, trigger ``timer``) on its schedule, and
``POST /v1/admin/credmon/sync`` (trigger ``manual``) on whichever replica
the request hits. Both take the short per-cycle lease in the shared state
first, so a manual run never overlaps a scheduled one. Whoever runs the
cycle writes the status record that ``GET /v1/admin/credmon`` serves, and
every outcome is counted in Prometheus (metrics.py ``credmon_sync_*``) in
the process that ran it.

The job's pod is not scraped, so every replica reads the status record
every ``poll_seconds`` and publishes the shared last success on its own
gauge (``publish_status``). That is a read only: no replica runs a cycle on
its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, Literal

import structlog

from af_mcp_broker.metrics import (
    credmon_sync_credentials_total,
    credmon_sync_duration_seconds,
    credmon_sync_last_cycle_users,
    credmon_sync_last_success_timestamp_seconds,
    credmon_sync_runs_total,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from af_mcp_broker.credmon.state import CredmonSyncState
    from af_mcp_broker.credmon.storer import CredmonStorer, SyncReport

log = structlog.get_logger(__name__)

# Most errors kept in the status record -- enough to diagnose, bounded so a
# credd outage across every user can't grow the Vault record without limit.
_MAX_STATUS_ERRORS = 20

# The per-user outcome label of the credmon metrics, and the SyncReport (and
# status record) field holding its per-kind counts.
_OUTCOME_FIELDS = (
    ("stored", "stored"),
    ("failed", "failed"),
    ("not_linked", "not_linked"),
    ("no_posix", "skipped_no_posix"),
    ("not_entitled", "not_entitled"),
    ("removed", "removed"),
)


#: What started a cycle: the credmon-sync CronJob, or the admin API.
CredmonTrigger = Literal["timer", "manual"]


class CredmonSyncService:
    """Runs credmon sync cycles one at a time, for the credmon-sync CronJob and on demand, and publishes the shared status on each replica."""

    def __init__(
        self,
        *,
        storer: CredmonStorer,
        state: CredmonSyncState,
        holder: str,
        interval_seconds: float,
        lease_ttl_seconds: float,
        poll_seconds: float,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._storer = storer
        self._state = state
        self._holder = holder
        self._interval = interval_seconds
        self._lease_ttl = lease_ttl_seconds
        self._poll = poll_seconds
        self._clock = clock
        self._task: asyncio.Task[None] | None = None

    @property
    def interval_seconds(self) -> float:
        """The longest gap between two scheduled cycles (CREDMON_SYNC_INTERVAL_SECONDS)."""
        return self._interval

    @property
    def kinds(self) -> list[str]:
        return self._storer.kind_names

    async def publish_status(self) -> None:
        """Publish the shared last success and the last cycle's per-kind counts on this process's gauges.

        Every replica does this, not only a process that ran a cycle: the
        scheduled cycles run in the credmon-sync job's pod, which Prometheus
        does not scrape, and a fresh replica's gauge would otherwise read 0
        and trip a stale-sync alert on max() across replicas.
        """
        status = await self._state.read_status()
        if status is None:
            return
        if status.get("last_success_at") is not None:
            credmon_sync_last_success_timestamp_seconds.set(
                float(status["last_success_at"])
            )
        # Cleared first, so a kind the last cycle no longer reports drops out.
        credmon_sync_last_cycle_users.clear()
        for metric_outcome, field in _OUTCOME_FIELDS:
            for kind, count in (status.get(field) or {}).items():
                credmon_sync_last_cycle_users.labels(
                    kind=kind, outcome=metric_outcome
                ).set(count)

    async def read_status(self) -> dict[str, Any] | None:
        return await self._state.read_status()

    async def run(self, trigger: CredmonTrigger) -> dict[str, Any] | None:
        """Run a cycle now if the lease is free; return the new status, or None when another run holds the lease."""
        previous = await self._state.read_status()
        if not await self._state.try_acquire_lease(
            self._holder, ttl_seconds=self._lease_ttl, now=self._clock()
        ):
            credmon_sync_runs_total.labels(
                outcome="skipped_lease", trigger=trigger
            ).inc()
            return None

        try:
            return await self._run_holding_lease(trigger, previous=previous)
        finally:
            # Release as soon as the cycle is over, so a manual run (or the
            # next scheduled one) is not refused ("already running") for the
            # rest of the lease TTL while nothing runs. The TTL still covers
            # a holder that crashes mid-cycle.
            await self._state.release_lease(self._holder, now=self._clock())

    async def _run_holding_lease(
        self, trigger: CredmonTrigger, *, previous: dict[str, Any] | None
    ) -> dict[str, Any]:
        started_at = self._clock()
        last_success_at = previous.get("last_success_at") if previous else None
        try:
            report = await self._storer.run_once()
        except Exception as exc:
            # Any cycle-level failure (Vault LIST down, a bug) must surface
            # as a recorded, counted failure, not an unrecorded crash.
            log.exception("credmon_sync.failed", trigger=trigger)
            status: dict[str, Any] = {
                "outcome": "failed",
                "trigger": trigger,
                "holder": self._holder,
                "started_at": started_at,
                "finished_at": self._clock(),
                "stored": {},
                "not_linked": {},
                "skipped_no_posix": {},
                "not_entitled": {},
                "failed": {},
                "removed": {},
                "errors": [f"cycle failed: {exc}"],
                "errors_truncated": 0,
                "last_success_at": last_success_at,
            }
        else:
            status = self._status_from_report(report, trigger, last_success_at)

        credmon_sync_runs_total.labels(outcome=status["outcome"], trigger=trigger).inc()
        credmon_sync_duration_seconds.observe(
            status["finished_at"] - status["started_at"]
        )
        if status["outcome"] != "failed":
            credmon_sync_last_success_timestamp_seconds.set(status["finished_at"])
        await self._state.write_status(status)
        return status

    def _status_from_report(
        self, report: SyncReport, trigger: CredmonTrigger, last_success_at: float | None
    ) -> dict[str, Any]:
        for metric_outcome, field in _OUTCOME_FIELDS:
            counts: dict[str, int] = getattr(report, field)
            for kind, count in counts.items():
                if count:
                    credmon_sync_credentials_total.labels(
                        kind=kind, outcome=metric_outcome
                    ).inc(count)
        data = asdict(report)
        errors: list[str] = data.pop("errors")
        if not report.failed:
            outcome = "success"
        elif any(report.stored.values()):
            outcome = "partial"
        else:
            # Nothing stored and something failed: the credmon is broken,
            # not partly working. Counting it as a success would keep the
            # stale-sync alert quiet while every store is rejected.
            outcome = "failed"
        return {
            **data,
            "outcome": outcome,
            "trigger": trigger,
            "holder": self._holder,
            "errors": errors[:_MAX_STATUS_ERRORS],
            "errors_truncated": max(0, len(errors) - _MAX_STATUS_ERRORS),
            "last_success_at": report.finished_at
            if outcome != "failed"
            else last_success_at,
        }

    def start(self) -> None:
        """Start publishing the shared status every ``poll_seconds`` (idempotent)."""
        if self._task is None:
            self._task = asyncio.create_task(
                self._loop(), name="credmon-status-publisher"
            )

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        while True:
            # Sleep first: a pod that just booted (or a test app) must not hit
            # Vault at the instant of startup.
            await asyncio.sleep(self._poll)
            try:
                await self.publish_status()
            except Exception as exc:  # noqa: BLE001 -- keep publishing; the next poll retries
                # Status storage itself failed (e.g. Vault down): log and
                # keep polling -- the stale last-success gauge is what tells
                # the operator, not a dead task.
                log.warning(
                    "credmon_sync.publish_failed",
                    error=str(exc),
                    exc_type=type(exc).__name__,
                )
