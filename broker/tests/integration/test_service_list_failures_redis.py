"""Integration tests: a service-wide tools/list failure is shared across replicas via a real redis server (issue #719; see the ``shared_state_url`` fixture)."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from af_mcp_broker.service_registry import ServiceRegistry
from af_mcp_broker.shared_state import RedisSharedState

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.usefixtures("unpinned_loggers")


@pytest.fixture
async def replicas(shared_state_url: str) -> AsyncIterator[list[ServiceRegistry]]:
    # A prefix per test keeps parallel tests on the session's server apart.
    prefix = f"test-{uuid.uuid4().hex}:"
    states = [RedisSharedState(shared_state_url, key_prefix=prefix) for _ in range(2)]
    yield [ServiceRegistry(shared_state=state) for state in states]
    for state in states:
        await state.close()


async def test_a_failure_recorded_on_one_replica_is_read_on_the_other(
    replicas: list[ServiceRegistry],
) -> None:
    replica_a, replica_b = replicas
    assert await replica_b.recent_list_failure("rucio", "bob") is None

    await replica_a.record_list_failure("rucio", "timeout", "alice")

    assert await replica_b.recent_list_failure("rucio", "bob") == "timeout"


async def test_a_success_on_one_replica_clears_the_failure_on_the_other(
    replicas: list[ServiceRegistry],
) -> None:
    replica_a, replica_b = replicas
    await replica_a.record_list_failure("rucio", "unavailable", "alice")

    await replica_b.clear_list_failure("rucio", "bob")

    assert await replica_a.recent_list_failure("rucio", "alice") is None
