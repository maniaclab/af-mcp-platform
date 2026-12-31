"""Tests for app.py's lifespan helpers that don't require booting the full
FastAPI app (see test_dev_bypass.py / test_api.py for full-boot coverage).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest
from conftest import _DEFAULT_IDENTITY_PROVIDERS

import af_mcp_broker.app as app_module
import af_mcp_broker.config as config_module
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
# Settings only the server reads (issue #753): the jobs load Settings without
# them, so the server's lifespan refuses to start without each one, with the
# same error and config.* event Settings validation used to give.
# ---------------------------------------------------------------------------

_OAUTH21_ENTRY = {
    "type": "oauth21-direct",
    "alias": "hub.af",
    "targets": [],
    "authorization_endpoint": "https://hub.example/authorize",
    "token_endpoint": "https://hub.example/token",
    "issuer": "https://hub.example",
}
_SERVER_ONLY_ENV = {
    "BROKER_STATE_KEY": "Ue3v0v2xkqQZ3s7v7kq7cY3QpQ8l0m2n4p6r8t0v2x4=",
    "OAUTH21_CLIENT_ID": "https://mcp.example/.well-known/cimd",
    "BROKER_PUBLIC_ORIGIN": "https://mcp-portal.example",
    "OAUTH21_CLIENT_SECRET_HUB_AF": "s3cret",
    "NOTIFICATION_WEBHOOK_URL_OPS": "https://hooks.example/ops",
    "NOTIFICATION_MAILGUN_API_KEY_ADMINS_MAIL": "key-x",
}


@pytest.mark.parametrize(
    ("unset", "event", "message"),
    [
        (
            "BROKER_STATE_KEY",
            "config.oauth21_invalid",
            "broker_state_key (BROKER_STATE_KEY) must be set when "
            "identity_providers contains an oauth21-direct entry — it "
            "protects in-flight OAuth 2.1 linking flows.",
        ),
        (
            "OAUTH21_CLIENT_ID",
            "config.oauth21_invalid",
            "oauth21_client_id (OAUTH21_CLIENT_ID) must be set when "
            "identity_providers contains an oauth21-direct entry without "
            "its own client_id — it identifies the broker as an OAuth 2.1 "
            "client via its CIMD document.",
        ),
        (
            "BROKER_PUBLIC_ORIGIN",
            "config.oauth21_invalid",
            "broker_public_origin (BROKER_PUBLIC_ORIGIN) must be set when "
            "identity_providers contains an oauth21-direct entry — it is "
            "the canonical origin for the redirect_uri the broker sends "
            "to a backend AS and for the redirect_uris advertised in the "
            "CIMD document; the two must always agree.",
        ),
        (
            "OAUTH21_CLIENT_SECRET_HUB_AF",
            "config.oauth21_invalid",
            "OAUTH21_CLIENT_SECRET_HUB_AF must be set when oauth21-direct "
            "provider 'hub.af' sets confidential: true -- it is the client "
            "secret the broker authenticates to the backend AS with.",
        ),
        (
            "NOTIFICATION_WEBHOOK_URL_OPS",
            "config.notification_channel_invalid",
            "Notification channel 'ops': NOTIFICATION_WEBHOOK_URL_OPS is unset "
            "or empty; it must be the channel's https webhook URL.",
        ),
        (
            "NOTIFICATION_MAILGUN_API_KEY_ADMINS_MAIL",
            "config.notification_channel_invalid",
            "Notification channel 'admins-mail': "
            "NOTIFICATION_MAILGUN_API_KEY_ADMINS_MAIL is unset or empty.",
        ),
    ],
    ids=[
        "state-key",
        "client-id",
        "public-origin",
        "client-secret",
        "webhook-url",
        "mailgun-api-key",
    ],
)
def test_the_server_refuses_to_start_without_a_server_only_setting(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    unset: str,
    event: str,
    message: str,
) -> None:
    """Each check runs before the lifespan opens Postgres, so the DSN is never dialled."""
    monkeypatch.setenv(
        "IDENTITY_PROVIDERS",
        json.dumps(
            [
                *_DEFAULT_IDENTITY_PROVIDERS,
                {**_OAUTH21_ENTRY, "client_id": "hub-client", "confidential": True},
                {**_OAUTH21_ENTRY, "alias": "cimd-client"},
            ]
        ),
    )
    monkeypatch.setenv(
        "NOTIFICATION_CHANNELS",
        json.dumps(
            [
                {"name": "ops", "type": "slack"},
                {
                    "name": "admins-mail",
                    "type": "mailgun",
                    "mailgun": {
                        "domain": "mg.example.org",
                        "from": "AF <noreply@mg.example.org>",
                        "to": ["admins@example.org"],
                    },
                },
            ]
        ),
    )
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://broker@postgres.invalid/af")
    for name, value in _SERVER_ONLY_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(unset)
    events: list[str] = []
    original_error = config_module.log.error

    def _capture(name: str, **kwargs: Any) -> Any:
        events.append(name)
        return original_error(name, **kwargs)

    monkeypatch.setattr(config_module.log, "error", _capture)

    with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):  # noqa: SIM117
        with app_client_factory():
            pass

    assert event in events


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
