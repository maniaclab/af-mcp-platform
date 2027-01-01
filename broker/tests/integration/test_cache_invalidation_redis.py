"""Integration tests: link and revoke invalidate listing caches on every replica.

Each "replica" is its own ``ServiceRegistry``, aggregator and
``ListCacheInvalidator`` over its own client of one real redis server (see the
``shared_state_url`` fixture); nothing in the store path is mocked. The fake
backend client and request context are the ones ``test_mcp_aggregator.py``
uses for the listing cache itself.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING

import pytest
import structlog.testing
from blackhole_proxy_support import blackhole_proxy
from cache_invalidation_redis_support import (  # noqa: F401
    _eventually,
    _Replica,
    alice_fixture,
)
from conftest import AUDIENCE, ISSUER, find_available_port, run_redis_server
from mcp_aggregator_support import (
    _CountingListClient,
    _patch_context,
    _tool,
)

from af_mcp_broker.config import Settings
from af_mcp_broker.credentials.base import (
    CredentialKind,
    ExecutionModel,
    IssuedCredential,
)
from af_mcp_broker.mcp.aggregator import BackendProviders
from af_mcp_broker.mcp.cache_invalidation import ListCacheInvalidator
from af_mcp_broker.shared_state import RedisSharedState
from af_mcp_broker.wiring.credentials import build_credential_cache

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

    from af_mcp_broker.principal import Principal

pytestmark = pytest.mark.usefixtures("unpinned_loggers")


async def _await_subscribed(store_url: str, subscribers: int) -> None:
    """Block until *subscribers* subscribers are registered on the server."""
    probe = RedisSharedState(store_url)
    try:
        async with asyncio.timeout(5):
            while True:
                counts = await probe._client.pubsub_numsub(
                    probe._prefix + "list-cache-invalidation"
                )
                if counts[0][1] >= subscribers:
                    return
                await asyncio.sleep(0.02)
    finally:
        await probe.close()


@pytest.fixture
async def replicas(shared_state_url: str) -> AsyncIterator[tuple[_Replica, _Replica]]:
    pair = (
        _Replica(shared_state_url, _CountingListClient(tools=[_tool("widget_old")])),
        _Replica(shared_state_url, _CountingListClient(tools=[_tool("widget_old")])),
    )
    for replica in pair:
        replica.invalidator.start()
    await _await_subscribed(shared_state_url, len(pair))
    yield pair
    for replica in pair:
        await replica.stop()


async def _list_until(replica: _Replica, expected: list[str]) -> None:
    """List on *replica* until it serves *expected* (the invalidation arrived)."""

    async def served() -> bool:
        try:
            return await replica.list_tools() == expected
        except ConnectionError:
            return False  # the cached failure, until the invalidation arrives

    async with asyncio.timeout(5):
        while not await served():
            await asyncio.sleep(0.02)


async def test_a_link_on_one_replica_refreshes_the_other_replicas_cache(
    replicas: tuple[_Replica, _Replica],
    monkeypatch: pytest.MonkeyPatch,
    alice: Principal,
) -> None:
    replica_a, replica_b = replicas
    _patch_context(monkeypatch, alice, active_backend=None)
    assert await replica_b.list_tools() == ["widget_old"]  # cached on B
    replica_b.client.tools = [_tool("widget_new")]

    replica_a.invalidator.invalidate(alice.subject, "example")

    await _list_until(replica_b, ["widget_new"])


async def test_a_revoke_of_every_target_refreshes_the_other_replicas_cache(
    replicas: tuple[_Replica, _Replica],
    monkeypatch: pytest.MonkeyPatch,
    alice: Principal,
) -> None:
    """``revoke_all`` names no target, so every service's listing goes."""
    replica_a, replica_b = replicas
    _patch_context(monkeypatch, alice, active_backend=None)
    assert await replica_b.list_tools() == ["widget_old"]  # cached on B
    replica_b.client.tools = [_tool("widget_new")]

    replica_a.invalidator.revoke(alice.subject, None)

    await _list_until(replica_b, ["widget_new"])


async def test_a_link_clears_a_cached_failure_on_the_other_replica(
    replicas: tuple[_Replica, _Replica],
    monkeypatch: pytest.MonkeyPatch,
    alice: Principal,
) -> None:
    """The negative entry (30 s) cached before the caller linked is not served after."""
    replica_a, replica_b = replicas
    ctx = _patch_context(monkeypatch, alice, active_backend=None)
    ctx.recorded_state["__list_credential_status__:example"] = (False, "unavailable")
    replica_b.client.error = ConnectionError("refused")
    with pytest.raises(ConnectionError):
        await replica_b.provider._list_tools()
    replica_b.client.error = None
    replica_b.client.tools = [_tool("widget_new")]

    replica_a.invalidator.invalidate(alice.subject, "example")

    await _list_until(replica_b, ["widget_new"])


async def test_other_subjects_stay_cached_on_the_other_replica(
    replicas: tuple[_Replica, _Replica],
    monkeypatch: pytest.MonkeyPatch,
    alice: Principal,
    make_principal: Callable[..., Principal],
) -> None:
    replica_a, replica_b = replicas
    bob = make_principal(subject=f"bob-{uuid.uuid4()}")
    for principal in (alice, bob):
        _patch_context(monkeypatch, principal, active_backend=None)
        await replica_b.list_tools()
    assert replica_b.client.call_count == 2
    replica_b.client.tools = [_tool("widget_new")]

    replica_a.invalidator.invalidate(alice.subject, "example")
    _patch_context(monkeypatch, alice, active_backend=None)
    await _list_until(replica_b, ["widget_new"])
    assert replica_b.client.call_count == 3  # only alice was refetched

    _patch_context(monkeypatch, bob, active_backend=None)
    assert await replica_b.list_tools() == ["widget_old"]  # bob's entry is untouched


def _issued(target: str) -> IssuedCredential:
    return IssuedCredential(
        cred_class="test",
        target=target,
        kind=CredentialKind.BEARER,
        expires_at=time.time() + 3600,
        payload={"access_token": "placeholder"},
        audit_id="test-audit",
        source="test",
        execution_model=ExecutionModel.DELEGATED,
    )


async def test_a_revoke_on_one_replica_drops_the_credential_on_the_other(
    shared_state_url: str,
    alice: Principal,
) -> None:
    """Each replica's credential cache is in process; an unlink must still reach them all."""
    settings = Settings(oidc_issuer=ISSUER, oidc_audience=AUDIENCE)
    stores = (RedisSharedState(shared_state_url), RedisSharedState(shared_state_url))
    try:
        async with AsyncExitStack() as stack:
            cache_a, cache_b = (
                build_credential_cache(settings, store, BackendProviders(), stack)
                for store in stores
            )
            await _await_subscribed(shared_state_url, len(stores))
            await cache_b.put(alice.subject, "rucio", _issued("rucio"))
            await cache_b.put(alice.subject, "panda", _issued("panda"))

            await cache_a.revoke(alice.subject, "rucio")

            await _eventually(lambda: (alice.subject, "rucio") not in cache_b._entries)
            assert await cache_b.peek(alice.subject, "panda") is not None
    finally:
        for store in stores:
            await store.close()


async def test_revoke_all_on_one_replica_drops_targets_cached_only_on_the_other(
    shared_state_url: str,
    alice: Principal,
    make_principal: Callable[..., Principal],
) -> None:
    """``DELETE /v1/credential`` must reach a target the handling replica never cached."""
    bob = make_principal(subject=f"bob-{uuid.uuid4()}")
    settings = Settings(oidc_issuer=ISSUER, oidc_audience=AUDIENCE)
    stores = (RedisSharedState(shared_state_url), RedisSharedState(shared_state_url))
    try:
        async with AsyncExitStack() as stack:
            cache_a, cache_b = (
                build_credential_cache(settings, store, BackendProviders(), stack)
                for store in stores
            )
            await _await_subscribed(shared_state_url, len(stores))
            await cache_a.put(alice.subject, "rucio", _issued("rucio"))
            await cache_b.put(alice.subject, "panda", _issued("panda"))
            await cache_b.put(bob.subject, "panda", _issued("panda"))

            await cache_a.revoke_all(alice.subject)

            assert await cache_a.peek(alice.subject, "rucio") is None
            await _eventually(lambda: (alice.subject, "panda") not in cache_b._entries)
            assert await cache_b.peek(bob.subject, "panda") is not None
    finally:
        for store in stores:
            await store.close()


async def test_store_down_leaves_other_replicas_on_ttl_staleness(
    shared_state_url: str,
    unreachable_shared_state_url: str,
    monkeypatch: pytest.MonkeyPatch,
    alice: Principal,
) -> None:
    """With no store the broadcast cannot arrive; the other replica is no worse off than before this feature."""
    reachable = _Replica(
        shared_state_url, _CountingListClient(tools=[_tool("widget_old")])
    )
    cut_off = _Replica(
        unreachable_shared_state_url, _CountingListClient(tools=[_tool("widget_old")])
    )
    _patch_context(monkeypatch, alice, active_backend=None)
    await reachable.list_tools()
    reachable.client.tools = [_tool("widget_new")]
    try:
        reachable.invalidator.start()
        cut_off.invalidator.start()
        await _await_subscribed(shared_state_url, 1)
        cut_off.invalidator.invalidate(alice.subject, "example")
        await asyncio.sleep(0.5)
        assert await reachable.list_tools() == ["widget_old"]  # still the cached entry
    finally:
        await reachable.stop()
        await cut_off.stop()


async def test_resubscribing_after_a_store_restart_drops_every_cached_listing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    alice: Principal,
) -> None:
    """Messages sent while the store was down are lost, so recovery forgets everything cached."""
    port = find_available_port()
    client = _CountingListClient(tools=[_tool("widget_old")])
    with run_redis_server(tmp_path, port) as url:
        replica = _Replica(url, client)
        _patch_context(monkeypatch, alice, active_backend=None)
        await replica.list_tools()
        replica.invalidator.start()
        await _await_subscribed(url, 1)
    client.tools = [_tool("widget_new")]

    try:
        with structlog.testing.capture_logs() as logs:
            # The server is gone: the subscription fails and is retried.
            await _eventually(
                lambda: any(
                    e["event"] == "list_cache_invalidation.shared_state_unavailable"
                    for e in logs
                )
            )
            assert await replica.list_tools() == [
                "widget_old"
            ]  # TTL staleness meanwhile

            with run_redis_server(tmp_path, port) as url:
                await _eventually(
                    lambda: any(
                        e["event"] == "list_cache_invalidation.resubscribed"
                        for e in logs
                    )
                )
                assert await replica.list_tools() == ["widget_new"]
    finally:
        await replica.stop()


async def test_a_store_that_went_silent_is_reported_and_resubscribed(
    shared_state_url: str,
) -> None:
    """A dead store host drops packets without closing the connection; the subscriber must not hang on it."""
    invalidated_all: list[None] = []
    async with blackhole_proxy(shared_state_url) as proxy:
        store = RedisSharedState(proxy.url, subscriber_liveness_seconds=0.2)
        invalidator = ListCacheInvalidator(
            store,
            invalidate=lambda subject, target: None,
            invalidate_all=lambda: invalidated_all.append(None),
            forget_credential=lambda subject, target: None,
            forget_subject_credentials=lambda subject: None,
            forget_all_credentials=lambda: None,
            retry_delays=(0.05, 0.2),
        )
        try:
            with structlog.testing.capture_logs() as logs:
                invalidator.start()
                await _await_subscribed(shared_state_url, 1)

                proxy.blackholed = True
                await _eventually(
                    lambda: any(
                        e["event"] == "list_cache_invalidation.shared_state_unavailable"
                        for e in logs
                    )
                )
                # The proxy still accepts connections while it is silent: a
                # resubscription must not count until the server answers.
                await asyncio.sleep(0.5)
                assert not invalidated_all

                proxy.blackholed = False
                await _eventually(lambda: bool(invalidated_all))
                assert any(
                    e["event"] == "list_cache_invalidation.resubscribed" for e in logs
                )
        finally:
            await invalidator.stop()
            await store.close()
