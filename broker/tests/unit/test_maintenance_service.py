"""Tests for maintenance/service.py -- the maintenance-mode gate rules."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from af_mcp_broker import metrics
from af_mcp_broker.authorization import EntitlementPolicy
from af_mcp_broker.maintenance import (
    MaintenanceModeError,
    MaintenanceModeStore,
    MaintenanceState,
)
from af_mcp_broker.maintenance.service import (
    check_not_maintenance,
    check_not_maintenance_or_fail_open,
)
from af_mcp_broker.maintenance.store import InMemoryMaintenanceModeStore

if TYPE_CHECKING:
    from collections.abc import Callable


# The admin permission, granted the way policy.yaml grants it.
_POLICY = EntitlementPolicy(group_permissions={"af-admins": ["admin", "read_data"]})


async def test_a_pat_narrowed_without_admin_is_blocked(
    make_principal: Callable[..., object],
):
    """A PAT bypasses maintenance only when its effective permissions keep admin."""
    principal = make_principal(
        groups=["af-admins"], permission_grant=frozenset({"read_data"})
    )
    store = InMemoryMaintenanceModeStore()
    await store.set(
        MaintenanceState(enabled=True, reason="r", enabled_by="x", enabled_at=1.0)
    )

    with pytest.raises(MaintenanceModeError):
        await check_not_maintenance(principal, _POLICY, store)


async def test_admin_bypasses_maintenance(make_principal: Callable[..., object]):
    principal = make_principal(groups=["af-admins"])
    store = InMemoryMaintenanceModeStore()
    await store.set(
        MaintenanceState(enabled=True, reason="r", enabled_by="x", enabled_at=1.0)
    )

    assert await check_not_maintenance(principal, _POLICY, store) is None


async def test_non_admin_blocked_with_reason(make_principal: Callable[..., object]):
    principal = make_principal(groups=["atlas"])
    store = InMemoryMaintenanceModeStore()
    await store.set(
        MaintenanceState(
            enabled=True, reason="upgrading", enabled_by="x", enabled_at=1.0
        )
    )

    with pytest.raises(MaintenanceModeError) as exc_info:
        await check_not_maintenance(principal, _POLICY, store)
    assert "upgrading" in str(exc_info.value.detail)


async def test_disabled_maintenance_never_raises(make_principal: Callable[..., object]):
    principal = make_principal(groups=["atlas"])
    store = InMemoryMaintenanceModeStore()

    assert await check_not_maintenance(principal, _POLICY, store) is None


async def test_reason_none_produces_clean_detail_with_no_suffix(
    make_principal: Callable[..., object],
):
    principal = make_principal(groups=["atlas"])
    store = InMemoryMaintenanceModeStore()
    await store.set(
        MaintenanceState(enabled=True, reason=None, enabled_by="x", enabled_at=1.0)
    )

    with pytest.raises(MaintenanceModeError) as exc_info:
        await check_not_maintenance(principal, _POLICY, store)
    assert exc_info.value.detail == "The broker is in maintenance mode."


class _ExplodingMaintenanceModeStore(MaintenanceModeStore):
    """A store whose ``get()`` always raises -- proves an admin never reaches it."""

    async def start(self) -> None:
        raise NotImplementedError

    async def get(self) -> MaintenanceState:
        raise RuntimeError("store should never be read for an admin")

    async def set(self, state: MaintenanceState) -> None:
        raise NotImplementedError


async def test_admin_bypass_never_calls_store_get(
    make_principal: Callable[..., object],
):
    principal = make_principal(groups=["af-admins"])

    # The exploding store raises if read, so returning at all proves the admin
    # bypass never consulted it.
    assert (
        await check_not_maintenance(
            principal, _POLICY, _ExplodingMaintenanceModeStore()
        )
        is None
    )


async def test_fail_open_returns_the_block_for_a_non_admin(
    make_principal: Callable[..., object],
):
    store = InMemoryMaintenanceModeStore()
    await store.set(
        MaintenanceState(enabled=True, reason="r", enabled_by="x", enabled_at=1.0)
    )

    blocked = await check_not_maintenance_or_fail_open(
        make_principal(groups=["atlas"]), _POLICY, store
    )

    assert isinstance(blocked, MaintenanceModeError)


async def test_fail_open_admits_when_the_store_is_unreachable(
    make_principal: Callable[..., object],
):
    """A store outage lets non-admins through and is counted, not raised."""
    before = metrics.maintenance_store_unavailable_total._value.get()

    result = await check_not_maintenance_or_fail_open(
        make_principal(groups=["atlas"]), _POLICY, _ExplodingMaintenanceModeStore()
    )

    assert result is None
    assert metrics.maintenance_store_unavailable_total._value.get() == before + 1
