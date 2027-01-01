"""Unit tests for the lifetime-resource builders (``wiring/lifecycle.py``).

Each builder registers its close on the caller's ``AsyncExitStack``; the tests
check that closing the stack closes the resource, in reverse build order, and
that a failure after some builders ran still closes those.
"""

from __future__ import annotations

import socket
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
import structlog.testing

from af_mcp_broker.authorization import EntitlementPolicy
from af_mcp_broker.config import Settings
from af_mcp_broker.credentials import CredentialRegistry
from af_mcp_broker.credentials.stores import VaultLinkStores
from af_mcp_broker.maintenance.store import InMemoryMaintenanceModeStore
from af_mcp_broker.metering import InProcessMeteringBackend
from af_mcp_broker.service_registry import ServiceRegistry
from af_mcp_broker.shared_state import InMemorySharedState
from af_mcp_broker.usage import InMemoryUsageStore
from af_mcp_broker.vault_kv import VaultConnections
from af_mcp_broker.wiring import lifecycle
from af_mcp_broker.wiring.lifecycle import (
    build_credmon_service,
    open_shared_state,
    prime_jwks_cache,
    start_credmon_status_publisher,
    start_maintenance_store,
    start_metering_pipeline,
    start_metrics_server,
    start_usage_store,
)
from af_mcp_broker.wiring.services import IdentityTargets

if TYPE_CHECKING:
    from pathlib import Path


def _settings(**overrides: Any) -> Settings:
    return Settings(oidc_issuer="https://kc.invalid/realms/x", **overrides)


class _RecordingMaintenanceStore(InMemoryMaintenanceModeStore):
    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self._events = events

    async def start(self) -> None:
        self._events.append("maintenance.start")


class _RecordingSharedState(InMemorySharedState):
    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self._events = events

    async def close(self) -> None:
        self._events.append("shared_state.close")


class TestOpenSharedState:
    async def test_closes_when_the_stack_closes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[str] = []
        monkeypatch.setattr(
            lifecycle,
            "build_shared_state",
            lambda url, *, key_prefix: _RecordingSharedState(events),
        )

        async with AsyncExitStack() as stack:
            shared_state = open_shared_state(_settings(), stack)
            assert isinstance(shared_state, _RecordingSharedState)
            assert events == []

        assert events == ["shared_state.close"]


class TestStartMaintenanceStore:
    async def test_starts_the_store(self, monkeypatch: pytest.MonkeyPatch) -> None:
        events: list[str] = []
        monkeypatch.setattr(
            lifecycle,
            "build_maintenance_store",
            lambda settings, vaults, pool: _RecordingMaintenanceStore(events),
        )

        await start_maintenance_store(
            _settings(), VaultConnections(httpx2.AsyncClient()), None
        )

        assert events == ["maintenance.start"]


class _RecordingUsageStore(InMemoryUsageStore):
    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self._events = events

    async def aclose(self) -> None:
        self._events.append("usage.close")


class _RecordingMetering(InProcessMeteringBackend):
    def __init__(self, events: list[str], usage_store: InMemoryUsageStore) -> None:
        super().__init__(_settings(), usage_store)
        self._events = events

    async def aclose(self) -> None:
        self._events.append("metering.drain")
        await super().aclose()


class TestUsageAndMetering:
    async def test_usage_store_is_returned_then_closed_with_the_stack(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[str] = []
        built = _RecordingUsageStore(events)
        monkeypatch.setattr(
            lifecycle, "build_usage_store", lambda settings, pool: built
        )

        async with AsyncExitStack() as stack:
            store = await start_usage_store(_settings(), None, stack)
            assert store is built
            assert events == []

        assert events == ["usage.close"]

    async def test_metering_pipeline_is_returned_running_then_drained(self) -> None:
        async with AsyncExitStack() as stack:
            backend = await start_metering_pipeline(
                _settings(), InMemoryUsageStore(), stack
            )
            assert isinstance(backend, InProcessMeteringBackend)
            assert backend.is_running

        assert not backend.is_running

    async def test_metering_feeds_the_usage_store_it_is_given(self) -> None:
        usage_store = InMemoryUsageStore()
        async with AsyncExitStack() as stack:
            backend = await start_metering_pipeline(_settings(), usage_store, stack)

        assert backend.usage_store is usage_store

    async def test_metering_drains_before_the_usage_store_closes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[str] = []
        usage_store = _RecordingUsageStore(events)
        monkeypatch.setattr(
            lifecycle, "build_usage_store", lambda settings, pool: usage_store
        )
        monkeypatch.setattr(
            lifecycle,
            "build_metering_backend",
            lambda settings, store: _RecordingMetering(events, store),
        )

        async with AsyncExitStack() as stack:
            store = await start_usage_store(_settings(), None, stack)
            await start_metering_pipeline(_settings(), store, stack)

        assert events == ["metering.drain", "usage.close"]

    async def test_a_failure_after_both_started_closes_both(self) -> None:
        backends: list[InProcessMeteringBackend] = []

        async def _start_then_fail() -> None:
            async with AsyncExitStack() as stack:
                store = await start_usage_store(_settings(), None, stack)
                backends.append(
                    await start_metering_pipeline(_settings(), store, stack)
                )
                raise RuntimeError("later builder failed")

        with pytest.raises(RuntimeError, match="later builder failed"):
            await _start_then_fail()

        (backend,) = backends
        assert not backend.is_running


class TestStartMetricsServer:
    async def test_is_disabled_by_a_negative_port(self) -> None:
        async with AsyncExitStack() as stack:
            assert start_metrics_server(_settings(metrics_port=-1), stack) is None

    async def test_serves_on_the_returned_port_until_the_stack_closes(self) -> None:
        async with AsyncExitStack() as stack:
            port = start_metrics_server(_settings(metrics_port=0), stack)
            assert port is not None
            with socket.create_connection(("127.0.0.1", port), timeout=2):
                pass

        with pytest.raises(OSError):  # noqa: PT011 -- connection refused, any OSError subclass
            socket.create_connection(("127.0.0.1", port), timeout=2)


class TestBuildCredmonService:
    async def test_is_none_when_credmon_is_disabled(self) -> None:
        targets = IdentityTargets([], [], [], {}, {}, {}, {})

        result = await build_credmon_service(
            _settings(),
            targets=targets,
            credential_registry=CredentialRegistry(),
            policy=EntitlementPolicy(),
            service_registry=ServiceRegistry(),
            issuer=None,
            link_stores=VaultLinkStores(),
            vaults=VaultConnections(httpx2.AsyncClient()),
            principal_cache=None,
            http_client=httpx2.AsyncClient(),
        )

        assert result is None

    @pytest.mark.parametrize(
        ("x509_aliases", "expected"),
        [(["x509-atlas", "x509-dune"], {"x509": "mcp/x509"}), ([], {})],
    )
    async def test_enumerates_only_the_kinds_with_a_wired_store(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        x509_aliases: list[str],
        expected: dict[str, str],
    ) -> None:
        """x509 stores, one per entry, enumerate the one x509 prefix; a kind
        with no store enumerates nothing."""
        token_file = tmp_path / "token"
        token_file.write_text("storer-idtoken\n")
        settings = _settings(
            credmon_enabled=True,
            credmon_htcondor_api_url="https://htcondor-api.example",
            credmon_htcondor_api_token_file=str(token_file),
            credmon_user_domain="af.example.org",
            vault_addr="https://vault.invalid",
            vault_auth_role="r",
            vault_kv_root="mcp",
            token_store_backend="vault",
        )
        captured: dict[str, Any] = {}

        async def _capture(*_args: Any, **kwargs: Any) -> object:
            captured.update(kwargs)
            return object()

        monkeypatch.setattr(lifecycle, "build_credmon_sync", _capture)

        await build_credmon_service(
            settings,
            targets=IdentityTargets([], [], [], {}, {}, {}, {}),
            credential_registry=CredentialRegistry(),
            policy=EntitlementPolicy(),
            service_registry=ServiceRegistry(),
            issuer=None,
            link_stores=VaultLinkStores(
                x509={alias: object() for alias in x509_aliases}  # type: ignore[misc]
            ),
            vaults=VaultConnections(httpx2.AsyncClient()),
            principal_cache=None,
            http_client=httpx2.AsyncClient(),
        )

        assert captured["store_prefixes"] == expected


class TestStartCredmonStatusPublisher:
    async def test_is_a_no_op_when_credmon_is_disabled(self) -> None:
        async with AsyncExitStack() as stack:
            start_credmon_status_publisher(None, stack)


class TestPrimeJwksCache:
    async def test_a_failed_fetch_is_not_fatal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A booted app pins module loggers to its processor list, which hides
        # their events from capture_logs (see conftest's ``unpinned_loggers``).
        monkeypatch.setattr(
            lifecycle, "logger", structlog.get_logger(lifecycle.__name__)
        )

        async def _get_jwks(
            settings: Settings, http_client: httpx2.AsyncClient
        ) -> list[Any]:
            raise OSError("keycloak unreachable")

        monkeypatch.setattr(lifecycle, "get_jwks", _get_jwks)

        with structlog.testing.capture_logs() as logs:
            await prime_jwks_cache(_settings(), httpx2.AsyncClient())

        assert [
            (entry["event"], entry["log_level"], entry["error"]) for entry in logs
        ] == [("jwks.cache_prime_failed", "warning", "keycloak unreachable")]

    async def test_a_successful_fetch_primes_the_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[Settings] = []

        async def _get_jwks(
            settings: Settings, http_client: httpx2.AsyncClient
        ) -> list[Any]:
            calls.append(settings)
            return [{"kid": "k"}]

        monkeypatch.setattr(lifecycle, "get_jwks", _get_jwks)
        settings = _settings()

        await prime_jwks_cache(settings, httpx2.AsyncClient())

        assert calls == [settings]
