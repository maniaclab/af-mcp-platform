"""Tests for ``usage/service.py`` -- the usage rules shared by ``/v1`` and ``/mcp``.

The service owns who may read which usage: a caller reads their own by
default, and naming a subject (anyone's, their own included) needs the
admin permission; the admin views (activity, counts) need it too. The
service checks it itself, independently of any route dependency.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from af_mcp_broker.audit import AuditRecord
from af_mcp_broker.authorization import (
    PLATFORM_USAGE_READ,
    PLATFORM_USERS_READ,
    EntitlementPolicy,
)
from af_mcp_broker.usage import InMemoryUsageStore
from af_mcp_broker.usage.errors import UsageForbiddenError, UsageWindowError
from af_mcp_broker.usage.service import MAX_OUTCOMES_WINDOW, UsageService

if TYPE_CHECKING:
    from collections.abc import Callable

    from af_mcp_broker.principal import Principal

ADMIN_GROUP = "usage-admins"


def _record(**overrides: Any) -> AuditRecord:
    fields: dict[str, Any] = {
        "subject": "sub-abc",
        "uid": 1000,
        "permission": "read_data",
        "target": "rucio",
        "action": "rucio_list_dids",
        "action_type": "read",
        "args_summary": "scope=...",
        "timestamp": time.time(),
        "request_id": "req-1",
        "mcp_service": "rucio",
        "outcome": "success",
        "duration_ms": 10.0,
        "result_bytes": 100,
        "result_tokens_est": 1000,
    }
    fields.update(overrides)
    return AuditRecord(**fields)


@pytest.fixture
async def store() -> InMemoryUsageStore:
    store = InMemoryUsageStore()
    await store.record(_record())
    await store.record(_record(subject="sub-other", result_tokens_est=7))
    return store


@pytest.fixture
def service(store: InMemoryUsageStore) -> UsageService:
    policy = EntitlementPolicy(
        group_permissions={ADMIN_GROUP: [PLATFORM_USAGE_READ, PLATFORM_USERS_READ]}
    )
    return UsageService(store, policy)


@pytest.fixture
def user(make_principal: Callable[..., Principal]) -> Principal:
    return make_principal(subject="sub-abc")


@pytest.fixture
def admin(make_principal: Callable[..., Principal]) -> Principal:
    return make_principal(subject="sub-admin", groups=[ADMIN_GROUP])


class TestSummaryScoping:
    async def test_without_a_subject_returns_the_callers_own_usage(
        self, service: UsageService, user: Principal
    ) -> None:
        summary = await service.summary(user, None, 30)

        assert summary.subject == "sub-abc"
        assert summary.totals.calls == 1
        assert summary.totals.result_tokens_est == 1000

    async def test_another_subject_is_refused_without_admin(
        self, service: UsageService, user: Principal
    ) -> None:
        with pytest.raises(UsageForbiddenError) as excinfo:
            await service.summary(user, "sub-other", 30)

        assert excinfo.value.permission == PLATFORM_USAGE_READ

    async def test_naming_ones_own_subject_still_needs_admin(
        self, service: UsageService, user: Principal
    ) -> None:
        """``subject=`` is an admin parameter whatever it names, as on ``GET /v1/usage``."""
        with pytest.raises(UsageForbiddenError):
            await service.summary(user, "sub-abc", 30)

    async def test_a_pat_grant_without_admin_is_refused(
        self, service: UsageService, make_principal: Callable[..., Principal]
    ) -> None:
        narrowed = make_principal(
            subject="sub-admin", groups=[ADMIN_GROUP], permission_grant=frozenset()
        )

        with pytest.raises(UsageForbiddenError):
            await service.summary(narrowed, "sub-other", 30)

    async def test_another_subject_is_allowed_with_admin(
        self, service: UsageService, admin: Principal
    ) -> None:
        summary = await service.summary(admin, "sub-other", 30)

        assert summary.subject == "sub-other"
        assert summary.totals.result_tokens_est == 7

    async def test_admin_without_a_subject_reads_their_own_usage(
        self, service: UsageService, admin: Principal
    ) -> None:
        summary = await service.summary(admin, None, 30)

        assert summary.subject == "sub-admin"
        assert summary.totals.calls == 0


class TestSummaryWindow:
    @pytest.mark.parametrize(
        ("days", "expected_calls"),
        [(1, 1), (7, 1), (30, 2), (365, 2)],
    )
    async def test_days_selects_the_trailing_window(
        self,
        service: UsageService,
        store: InMemoryUsageStore,
        user: Principal,
        days: int,
        expected_calls: int,
    ) -> None:
        ten_days_ago = datetime.now(UTC) - timedelta(days=10)
        await store.record(_record(timestamp=ten_days_ago.timestamp()))

        summary = await service.summary(user, None, days)

        assert summary.window_days == days
        assert summary.totals.calls == expected_calls


class TestAdminViews:
    async def test_activity_is_refused_without_admin(
        self, service: UsageService, user: Principal
    ) -> None:
        with pytest.raises(UsageForbiddenError):
            await service.subject_activity(user, 365)

    async def test_activity_lists_every_seen_subject_for_an_admin(
        self, service: UsageService, admin: Principal
    ) -> None:
        activity = await service.subject_activity(admin, 365)

        assert {a.subject for a in activity} == {"sub-abc", "sub-other"}

    async def test_counts_are_refused_without_admin(
        self, service: UsageService, user: Principal
    ) -> None:
        with pytest.raises(UsageForbiddenError):
            await service.activity_counts(user, 30)

    async def test_counts_aggregate_every_subject_for_an_admin(
        self, service: UsageService, admin: Principal
    ) -> None:
        counts = await service.activity_counts(admin, 30)

        assert counts.active_subjects == 2
        assert counts.calls_by_service == {"rucio": 2}
        assert counts.users_by_service == {"rucio": 2}

    async def test_first_activity_day_is_refused_without_admin(
        self, service: UsageService, user: Principal
    ) -> None:
        with pytest.raises(UsageForbiddenError):
            await service.first_activity_day(user)

    async def test_first_activity_day_is_the_earliest_day_for_an_admin(
        self, service: UsageService, admin: Principal
    ) -> None:
        assert await service.first_activity_day(admin) == datetime.now(tz=UTC).date()


class TestOutcomes:
    async def test_refused_without_admin(
        self, service: UsageService, user: Principal
    ) -> None:
        with pytest.raises(UsageForbiddenError) as excinfo:
            await service.outcomes(user)

        assert excinfo.value.permission == PLATFORM_USAGE_READ

    async def test_defaults_to_the_last_24_hours_of_every_subject(
        self, service: UsageService, store: InMemoryUsageStore, admin: Principal
    ) -> None:
        two_days_ago = datetime.now(UTC) - timedelta(days=2)
        await store.record(_record(timestamp=two_days_ago.timestamp()))
        await store.record(
            _record(outcome="error", error_class="backend_timeout", error="slow")
        )

        result = await service.outcomes(admin)

        assert result.until - result.since == timedelta(hours=24)
        assert result.group_by == "method"
        assert (result.totals.calls, result.totals.errors) == (3, 1)
        (group,) = result.groups
        assert (group.key, group.calls, group.errors, group.subjects) == (
            "rucio_list_dids",
            3,
            1,
            2,
        )
        assert group.error_rate == pytest.approx(1 / 3)
        (failure,) = result.top_errors
        assert (failure.error_class, failure.error, failure.calls) == (
            "backend_timeout",
            "slow",
            1,
        )
        assert (failure.fingerprint, failure.recurring) == ("slow", False)
        assert failure.audit_id

    async def test_leaves_out_groups_without_errors_unless_asked(
        self, service: UsageService, store: InMemoryUsageStore, admin: Principal
    ) -> None:
        await store.record(_record(action="rucio_list_files"))
        await store.record(
            _record(outcome="error", error_class="backend_timeout", error="slow")
        )

        default = await service.outcomes(admin)
        everything = await service.outcomes(admin, include_error_free=True)

        assert [g.key for g in default.groups] == ["rucio_list_dids"]
        assert [g.key for g in everything.groups] == [
            "rucio_list_dids",
            "rucio_list_files",
        ]
        # The totals count every call either way (the store's two, and these).
        assert (default.totals.calls, default.totals.errors) == (4, 1)
        assert default.totals == everything.totals

    async def test_keeps_every_hour_of_the_hourly_series(
        self, service: UsageService, store: InMemoryUsageStore, admin: Principal
    ) -> None:
        # An hour without an error still says how busy the gateway was, and
        # dropping it would leave a gap in the series.
        await store.record(_record(timestamp=time.time() - 2 * 3600))
        await store.record(
            _record(outcome="error", error_class="backend_timeout", error="slow")
        )

        result = await service.outcomes(admin, group_by="hour")

        assert len(result.groups) == 2
        assert [g.errors for g in result.groups] == [0, 1]

    async def test_passes_the_window_grouping_and_filters_through(
        self, service: UsageService, store: InMemoryUsageStore, admin: Principal
    ) -> None:
        until = datetime.now(UTC) + timedelta(minutes=1)
        since = until - timedelta(hours=2)
        await store.record(_record(subject="sub-other", mcp_service="condor"))

        result = await service.outcomes(
            admin,
            since=since,
            until=until,
            group_by="subject",
            service="rucio",
            error_limit=5,
            include_error_free=True,
        )

        assert (result.since, result.until, result.service) == (since, until, "rucio")
        assert {g.key: g.calls for g in result.groups} == {
            "sub-abc": 1,
            "sub-other": 1,
        }

    async def test_a_naive_datetime_is_read_as_utc(
        self, service: UsageService, admin: Principal
    ) -> None:
        until = datetime(2026, 12, 10, 18, 0)  # noqa: DTZ001 -- the case under test

        result = await service.outcomes(admin, until=until)

        assert result.until == until.replace(tzinfo=UTC)
        assert result.since == datetime(2026, 12, 9, 18, 0, tzinfo=UTC)

    @pytest.mark.parametrize(
        ("since_offset", "until_offset"),
        [
            # Empty or backwards.
            (timedelta(0), timedelta(0)),
            (timedelta(hours=1), timedelta(0)),
            # Longer than the widest window.
            (-MAX_OUTCOMES_WINDOW - timedelta(seconds=1), timedelta(0)),
        ],
    )
    async def test_an_invalid_window_is_refused(
        self,
        service: UsageService,
        admin: Principal,
        since_offset: timedelta,
        until_offset: timedelta,
    ) -> None:
        now = datetime.now(UTC)

        with pytest.raises(UsageWindowError):
            await service.outcomes(
                admin, since=now + since_offset, until=now + until_offset
            )
