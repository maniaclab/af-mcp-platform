"""Tests for app.py's lifespan helpers that don't require booting the full
FastAPI app (see test_dev_bypass.py / test_api.py for full-boot coverage).
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

import af_mcp_broker.app as app_module
from af_mcp_broker.feedback.store import PostgresFeedbackStore
from af_mcp_broker.maintenance.store import PostgresMaintenanceModeStore
from af_mcp_broker.mcp.middleware.authorization_mw import AuthorizationMiddleware
from af_mcp_broker.metering import InProcessMeteringBackend
from af_mcp_broker.notifications.delivery import NotificationWorker
from af_mcp_broker.notifications.store import PostgresNotificationStore
from af_mcp_broker.shared_state import RedisSharedState
from af_mcp_broker.usage.postgres import PostgresUsageStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


# ---------------------------------------------------------------------------
# Fail-closed startup validation (issue #60): a backend that omits
# `required_permission` relies on the credential layer as its sole
# authorization gate. If no credential provider resolves for its target
# either, there is no gate at all -- the broker must refuse to start.
# ---------------------------------------------------------------------------


def _write_services(tmp_path: Path, text: str) -> str:
    path = tmp_path / "services.yaml"
    path.write_text(text)
    return str(path)


def test_omitted_permission_with_credential_provider_starts_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_client_factory: Callable[..., Any],
) -> None:
    """Omitting required_permission is allowed as long as the credential
    layer actually gates the backend. Here that's via ``auth_type: x509``,
    gated by conftest's default `identity_providers` entry (alias "x509",
    targets ["ami"]) -- so this backend has a real gate (a mintable
    credential) even without a declared permission.
    """
    monkeypatch.setenv(
        "SERVICES_FILE",
        _write_services(
            tmp_path,
            "services:\n"
            "  - name: ami\n"
            "    prefix: ami\n"
            "    url: http://ami.invalid/mcp\n"
            "    auth_type: x509\n",
        ),
    )

    with app_client_factory() as (client, _):
        resp = client.get("/v1/healthz")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"status": "ok"}


def test_omitted_permission_without_credential_provider_refuses_to_start(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_client_factory: Callable[..., Any],
) -> None:
    """A backend that omits required_permission AND has no credential
    provider resolving for its target (here: `auth_type: bearer`, the
    default, with no `identity_providers` entry naming it) has no
    authorization gate at all -- neither a declared permission nor a
    mintable credential. The broker must refuse to start naming the
    offending backend rather than silently exposing it to any authenticated
    caller.
    """
    monkeypatch.setenv(
        "SERVICES_FILE",
        _write_services(
            tmp_path,
            "services:\n"
            "  - name: mystery\n"
            "    prefix: mystery\n"
            "    url: http://mystery.invalid/mcp\n"
            "    auth_type: bearer\n",
        ),
    )
    # This services.yaml has no auth_type: x509 backend at all, so drop
    # conftest's default x509 entry (targets ["ami"], absent here) -- an
    # x509 entry targeting a nonexistent backend would trip the OTHER
    # direction of the coverage check before we ever reach the assertion
    # this test cares about.
    monkeypatch.setenv("IDENTITY_PROVIDERS", "[]")

    with pytest.raises(RuntimeError, match="mystery"):  # noqa: SIM117
        with app_client_factory():
            pass


# ---------------------------------------------------------------------------
# /mcp transport mode startup check (issue #128): mcp_stateless_http=False
# only pins a session safely with more than one replica if something in
# front of the broker (e.g. client-IP-hash ingress affinity) provides it,
# which the broker itself cannot see -- so this can only warn, never refuse
# to start (unlike the fail-closed permission check above).
# ---------------------------------------------------------------------------


def test_stateful_multi_replica_warns_at_startup(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
) -> None:
    monkeypatch.setenv("MCP_STATELESS_HTTP", "false")
    monkeypatch.setenv("MCP_REPLICA_COUNT", "2")
    monkeypatch.setenv("ALLOW_PER_REPLICA_STATE", "true")

    events: list[tuple[str, dict[str, Any]]] = []
    original_warning = app_module.logger.warning

    def _capture(event: str, **kwargs: Any) -> Any:
        events.append((event, kwargs))
        return original_warning(event, **kwargs)

    monkeypatch.setattr(app_module.logger, "warning", _capture)

    with app_client_factory():
        pass

    matches = [
        kwargs for event, kwargs in events if event == "mcp.stateful_multi_replica"
    ]
    assert matches, events
    assert matches[0]["replica_count"] == 2


# ---------------------------------------------------------------------------
# Maintenance-mode backend startup check: the in_memory backend is
# process-local, so it can't propagate a toggle across replicas -- warn
# (never fail), the same shape as the mcp.stateful_multi_replica check above.
# ---------------------------------------------------------------------------


def test_warns_when_in_memory_maintenance_backend_with_multiple_replicas(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
) -> None:
    monkeypatch.setenv("MCP_REPLICA_COUNT", "3")
    monkeypatch.setenv("ALLOW_PER_REPLICA_STATE", "true")
    monkeypatch.setenv("MAINTENANCE_MODE_BACKEND", "in_memory")

    events: list[tuple[str, dict[str, Any]]] = []
    original_warning = app_module.logger.warning

    def _capture(event: str, **kwargs: Any) -> Any:
        events.append((event, kwargs))
        return original_warning(event, **kwargs)

    monkeypatch.setattr(app_module.logger, "warning", _capture)

    with app_client_factory():
        pass

    matches = [
        kwargs
        for event, kwargs in events
        if event == "maintenance.in_memory_multi_replica"
    ]
    assert matches, events
    assert matches[0]["replica_count"] == 3


@pytest.mark.parametrize(
    "replica_count",
    [
        "1",  # single replica is the in_memory default's home turf
        None,  # replica count unknown -- nothing to warn about
    ],
)
def test_maintenance_mode_warning_does_not_fire_at_safe_replica_counts(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    replica_count: str | None,
) -> None:
    if replica_count is not None:
        monkeypatch.setenv("MCP_REPLICA_COUNT", replica_count)
        monkeypatch.setenv("ALLOW_PER_REPLICA_STATE", "true")

    events: list[tuple[str, dict[str, Any]]] = []
    original_warning = app_module.logger.warning

    def _capture(event: str, **kwargs: Any) -> Any:
        events.append((event, kwargs))
        return original_warning(event, **kwargs)

    monkeypatch.setattr(app_module.logger, "warning", _capture)

    with app_client_factory():
        pass

    assert not any(
        event == "maintenance.in_memory_multi_replica" for event, _ in events
    )


def test_maintenance_mode_warning_does_not_fire_for_replica_visible_backend(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    postgres_dsn: str,
) -> None:
    """The postgres backend is visible to every replica, so it needs no warning even at replica_count > 1 -- unlike the in_memory default above."""
    monkeypatch.setenv("MAINTENANCE_MODE_BACKEND", "postgres")
    monkeypatch.setenv("POSTGRES_DSN", postgres_dsn)
    monkeypatch.setenv("MCP_REPLICA_COUNT", "3")
    monkeypatch.setenv("ALLOW_PER_REPLICA_STATE", "true")

    events: list[tuple[str, dict[str, Any]]] = []
    original_warning = app_module.logger.warning

    def _capture(event: str, **kwargs: Any) -> Any:
        events.append((event, kwargs))
        return original_warning(event, **kwargs)

    monkeypatch.setattr(app_module.logger, "warning", _capture)

    with app_client_factory():
        pass

    assert not any(
        event == "maintenance.in_memory_multi_replica" for event, _ in events
    )


def _spy_on_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[asyncpg.Pool], dict[str, asyncpg.Pool], list[str]]:
    """Record every pool asyncpg creates, the pool each Postgres store is given, and the shutdown order of the pool and of the workers that write through it."""
    pools: list[asyncpg.Pool] = []
    store_pools: dict[str, asyncpg.Pool] = {}
    events: list[str] = []

    real_create_pool = asyncpg.create_pool

    def _create_pool(*args: Any, **kwargs: Any) -> asyncpg.Pool:
        pool = real_create_pool(*args, **kwargs)
        pools.append(pool)
        return pool

    monkeypatch.setattr(asyncpg, "create_pool", _create_pool)

    real_close = asyncpg.Pool.close

    async def _close(self: asyncpg.Pool) -> None:
        events.append("pool.close")
        await real_close(self)

    monkeypatch.setattr(asyncpg.Pool, "close", _close)

    for store in (
        PostgresUsageStore,
        PostgresMaintenanceModeStore,
        PostgresFeedbackStore,
        PostgresNotificationStore,
    ):
        real_init = store.__init__

        def _init(
            self: Any,
            pool: asyncpg.Pool,
            *,
            _real: Any = real_init,
            _name: str = store.__name__,
        ) -> None:
            store_pools[_name] = pool
            _real(self, pool)

        monkeypatch.setattr(store, "__init__", _init)

    for owner, method, event in (
        (InProcessMeteringBackend, "aclose", "metering.drained"),
        (NotificationWorker, "stop", "notification_worker.stopped"),
    ):
        real = getattr(owner, method)

        async def _stopped(
            self: Any, *, _real: Any = real, _event: str = event
        ) -> None:
            await _real(self)
            events.append(_event)

        monkeypatch.setattr(owner, method, _stopped)

    return pools, store_pools, events


def test_the_lifespan_opens_one_postgres_pool_for_every_store_and_closes_it_last(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    postgres_dsn: str,
) -> None:
    """Issue #670: every feature that keeps state in Postgres shares one pool, closed only after the metering pipeline has drained into the usage store and the outbox worker has stopped."""
    monkeypatch.setenv("POSTGRES_DSN", postgres_dsn)
    monkeypatch.setenv("POSTGRES_POOL_MAX_SIZE", "4")
    monkeypatch.setenv("USAGE_STORE_BACKEND", "postgres")
    monkeypatch.setenv("MAINTENANCE_MODE_BACKEND", "postgres")
    monkeypatch.setenv("FEEDBACK_ENABLED", "true")
    monkeypatch.setenv(
        "NOTIFICATION_CHANNELS", json.dumps([{"name": "ops", "type": "slack"}])
    )
    monkeypatch.setenv(
        "NOTIFICATION_WEBHOOK_URL_OPS", "https://hooks.slack.example/services/x"
    )
    pools, store_pools, events = _spy_on_postgres(monkeypatch)

    with app_client_factory():
        (pool,) = pools
        assert pool.get_max_size() == 4
        assert store_pools == {
            "PostgresUsageStore": pool,
            "PostgresMaintenanceModeStore": pool,
            "PostgresFeedbackStore": pool,
            "PostgresNotificationStore": pool,
        }
        assert events == []

    assert events == ["notification_worker.stopped", "metering.drained", "pool.close"]


def test_the_lifespan_opens_no_postgres_pool_when_no_feature_needs_it(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    postgres_dsn: str,
) -> None:
    """A DSN alone opens nothing: only a feature that keeps state in Postgres does."""
    monkeypatch.setenv("POSTGRES_DSN", postgres_dsn)
    pools, _, _ = _spy_on_postgres(monkeypatch)

    with app_client_factory():
        pass

    assert pools == []


def test_lifespan_teardown_flushes_tracing(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(app_module, "shutdown_tracing", lambda: calls.append(True))

    with app_client_factory():
        pass

    assert calls == [True]


def test_lifespan_initializes_and_shuts_down_otel_metrics(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        app_module, "init_otel_metrics", lambda _settings: calls.append("init")
    )
    monkeypatch.setattr(
        app_module, "shutdown_otel_metrics", lambda: calls.append("shutdown")
    )

    with app_client_factory():
        assert calls == ["init"]

    assert calls == ["init", "shutdown"]


@pytest.mark.parametrize(
    ("stateless_http", "replica_count"),
    [
        ("true", "2"),  # safe default, even at replicaCount > 1
        ("false", "1"),  # stateful is fine at a single replica
        ("false", None),  # replica count unknown -- nothing to warn about
    ],
)
def test_stateful_multi_replica_warning_does_not_fire_when_safe(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    stateless_http: str,
    replica_count: str | None,
) -> None:
    monkeypatch.setenv("MCP_STATELESS_HTTP", stateless_http)
    if replica_count is not None:
        monkeypatch.setenv("MCP_REPLICA_COUNT", replica_count)
        monkeypatch.setenv("ALLOW_PER_REPLICA_STATE", "true")

    events: list[tuple[str, dict[str, Any]]] = []
    original_warning = app_module.logger.warning

    def _capture(event: str, **kwargs: Any) -> Any:
        events.append((event, kwargs))
        return original_warning(event, **kwargs)

    monkeypatch.setattr(app_module.logger, "warning", _capture)

    with app_client_factory():
        pass

    assert not any(event == "mcp.stateful_multi_replica" for event, _ in events)


# ---------------------------------------------------------------------------
# Shared cross-replica state (shared_state.py): more than one replica needs a
# shared store, or an explicit opt-in to per-replica state.
# ---------------------------------------------------------------------------


def test_multi_replica_without_shared_state_refuses_to_start(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
) -> None:
    monkeypatch.setenv("MCP_REPLICA_COUNT", "2")

    with pytest.raises(ValueError, match="SHARED_STATE_URL"):  # noqa: SIM117
        with app_client_factory():
            pass


def test_per_replica_state_escape_hatch_warns_at_startup(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
) -> None:
    monkeypatch.setenv("MCP_REPLICA_COUNT", "2")
    monkeypatch.setenv("ALLOW_PER_REPLICA_STATE", "true")

    events: list[tuple[str, dict[str, Any]]] = []
    original_warning = app_module.logger.warning

    def _capture(event: str, **kwargs: Any) -> Any:
        events.append((event, kwargs))
        return original_warning(event, **kwargs)

    monkeypatch.setattr(app_module.logger, "warning", _capture)

    with app_client_factory():
        pass

    matches = [
        kwargs for event, kwargs in events if event == "shared_state.per_replica_state"
    ]
    assert matches, events
    assert matches[0]["replica_count"] == 2


def test_shared_state_url_backs_the_unlock_limiter(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    shared_state_url: str,
) -> None:
    monkeypatch.setenv("MCP_REPLICA_COUNT", "2")
    monkeypatch.setenv("SHARED_STATE_URL", shared_state_url)

    with app_client_factory() as (client, _state):
        cache = client.app.state.broker.credential_cache
        assert isinstance(cache._shared_state.primary, RedisSharedState)


def test_shared_state_url_backs_the_tool_rate_limits(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    shared_state_url: str,
) -> None:
    monkeypatch.setenv("MCP_REPLICA_COUNT", "2")
    monkeypatch.setenv("SHARED_STATE_URL", shared_state_url)

    with app_client_factory() as (client, _state):
        authorization_mw = next(
            mw
            for mw in client.app.state.broker.mcp_aggregator.middleware
            if isinstance(mw, AuthorizationMiddleware)
        )
        assert isinstance(authorization_mw.shared_state.primary, RedisSharedState)


def test_malformed_shared_state_url_refuses_to_start(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
) -> None:
    monkeypatch.setenv("SHARED_STATE_URL", "http://cache:6379")

    with pytest.raises(ValueError, match="redis://"):  # noqa: SIM117
        with app_client_factory():
            pass


def test_importing_the_app_builds_no_entitlement_policy() -> None:
    """The aggregator is built by the lifespan from the loaded policy, so no
    stand-in policy exists before it. A fresh interpreter, because the module
    under test is already imported here."""
    script = (
        "from af_mcp_broker.authorization import EntitlementPolicy\n"
        "built = []\n"
        "original_init = EntitlementPolicy.__init__\n"
        "def counting_init(self, *args, **kwargs):\n"
        "    built.append(self)\n"
        "    original_init(self, *args, **kwargs)\n"
        "EntitlementPolicy.__init__ = counting_init\n"
        "import af_mcp_broker.app\n"
        "print(len(built))\n"
    )

    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip().splitlines()[-1] == "0"


def test_each_lifespan_entry_builds_its_own_aggregator(
    app_client_factory: Callable[..., Any],
) -> None:
    with app_client_factory() as (client, _state):
        first = client.app.state.broker.mcp_aggregator
    with app_client_factory() as (client, _state):
        second = client.app.state.broker.mcp_aggregator

    assert first is not second
