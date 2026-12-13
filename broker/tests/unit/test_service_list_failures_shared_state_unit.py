"""Unit tests for the area ``test_service_list_failures_redis.py`` covers; the integration tests live in ``integration/test_service_list_failures_redis.py``."""

from __future__ import annotations

import pytest
import structlog.testing

from af_mcp_broker.service_registry import ServiceRegistry
from af_mcp_broker.shared_state import RedisSharedState

pytestmark = pytest.mark.usefixtures("unpinned_loggers")


async def test_store_down_falls_back_to_this_replica_s_own_record(
    unreachable_shared_state_url: str,
) -> None:
    store = RedisSharedState(unreachable_shared_state_url)
    registry = ServiceRegistry(shared_state=store)
    try:
        with structlog.testing.capture_logs() as logs:
            await registry.record_list_failure("rucio", "unavailable", "alice")
            seen = await registry.recent_list_failure("rucio", "bob")
            await registry.clear_list_failure("rucio", "alice")
            cleared = await registry.recent_list_failure("rucio", "bob")
    finally:
        await store.close()

    assert seen == "unavailable"
    assert cleared is None
    events = {e["event"] for e in logs}
    assert "service_registry.shared_state_unavailable" in events
