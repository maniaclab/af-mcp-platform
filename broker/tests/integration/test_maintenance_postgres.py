"""Tests for PostgresMaintenanceModeStore against a REAL ephemeral postgres (no mocks -- see conftest.py's postgres_dsn fixture)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from af_mcp_broker.maintenance import MaintenanceState
from af_mcp_broker.maintenance.store import PostgresMaintenanceModeStore

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import asyncpg


@pytest.fixture
async def store(
    postgres_pool: asyncpg.Pool,
) -> AsyncIterator[PostgresMaintenanceModeStore]:
    s = PostgresMaintenanceModeStore(postgres_pool)
    await s.start()
    return s


async def test_default_state_is_disabled(store: PostgresMaintenanceModeStore) -> None:
    state = await store.get()
    assert state.enabled is False


async def test_set_then_get_roundtrips(store: PostgresMaintenanceModeStore) -> None:
    written = MaintenanceState(
        enabled=True, reason="upgrading", enabled_by="admin-sub", enabled_at=1234.0
    )
    await store.set(written)
    assert await store.get() == written


async def test_set_overwrites_previous_non_default_state(
    store: PostgresMaintenanceModeStore,
) -> None:
    await store.set(
        MaintenanceState(enabled=True, reason="a", enabled_by="x", enabled_at=1.0)
    )
    second = MaintenanceState(
        enabled=False, reason=None, enabled_by=None, enabled_at=None
    )
    await store.set(second)
    assert await store.get() == second


async def test_start_ddl_is_idempotent(postgres_pool: asyncpg.Pool) -> None:
    first = PostgresMaintenanceModeStore(postgres_pool)
    await first.start()
    second = PostgresMaintenanceModeStore(postgres_pool)
    await second.start()
    written = MaintenanceState(
        enabled=True, reason="upgrading", enabled_by="admin-sub", enabled_at=1234.0
    )
    await second.set(written)
    assert await first.get() == written
