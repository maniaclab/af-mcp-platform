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
from af_mcp_broker.usage.errors import UsageForbiddenError
from af_mcp_broker.usage.service import UsageService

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
