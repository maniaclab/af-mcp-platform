"""Unit tests for the credential-subsystem builders (``wiring/credentials.py``)."""

from __future__ import annotations

import asyncio
import time
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
import structlog.testing
from cryptography.fernet import Fernet
from pydantic import SecretStr
from vault_fakes import FakeVault

from af_mcp_broker.config import (
    BrokerIssuedProviderConfig,
    KeycloakBrokeredProviderConfig,
    OAuth21DirectProviderConfig,
    Settings,
    X509ProviderConfig,
)
from af_mcp_broker.credentials import (
    BrokerIssuedProvider,
    BrokerTokenIssuer,
    CredentialCache,
    CredentialRegistry,
    InMemoryTokenStore,
    OAuth21Provider,
    OIDCProvider,
    VaultTokenStore,
    X509Provider,
)
from af_mcp_broker.credentials.base import (
    CredentialKind,
    ExecutionModel,
    IssuedCredential,
)
from af_mcp_broker.credentials.stores import VaultLinkStores
from af_mcp_broker.credentials.x509_vault import VaultX509Store
from af_mcp_broker.mcp.cache_invalidation import LIST_CACHE_INVALIDATION_CHANNEL
from af_mcp_broker.service_registry import ServiceRegistry, ServiceSpec
from af_mcp_broker.shared_state import (
    InMemorySharedState,
    SharedStateUnavailableError,
)
from af_mcp_broker.vault_kv import VaultConnections
from af_mcp_broker.wiring.credentials import (
    build_broker_token_issuer,
    build_credential_cache,
    build_credential_providers,
    build_state_cipher,
    resolve_x509_provider,
)

if TYPE_CHECKING:
    from pathlib import Path

_ORIGIN = "https://mcp.example.com"


def _oauth21_entry() -> OAuth21DirectProviderConfig:
    return OAuth21DirectProviderConfig(
        alias="backend-as",
        targets=["backend"],
        authorization_endpoint="https://as.invalid/authorize",
        token_endpoint="https://as.invalid/token",
        issuer="https://as.invalid",
    )


def _settings(**overrides: Any) -> Settings:
    fields: dict[str, Any] = {
        "oidc_issuer": "https://kc.invalid/realms/x",
        "vault_addr": "https://vault.invalid",
        "vault_kv_root": "mcp",
        "vault_auth_role": "r",
        "broker_public_origin": _ORIGIN,
        "broker_state_key": Fernet.generate_key().decode(),
        "oauth21_client_id": f"{_ORIGIN}/.well-known/cimd",
    }
    return Settings(**{**fields, **overrides})


def _x509_entry(alias: str, voms: str, targets: list[str]) -> X509ProviderConfig:
    return X509ProviderConfig(
        voms=voms, alias=alias, targets=targets, service_url="http://v.invalid"
    )


def _x509_registry(*names: str) -> ServiceRegistry:
    """A registry holding one ``auth_type: x509`` service per name, in order."""
    registry = ServiceRegistry()
    for name in names:
        registry.register(
            ServiceSpec(
                name=name,
                prefix=name.replace("-", "_"),
                url=f"http://{name}.invalid/mcp",
                transport="http",
                required_permission="read_data",
                auth_type="x509",
            )
        )
    return registry


@pytest.fixture
def vaults() -> VaultConnections:
    return VaultConnections(httpx2.AsyncClient())


class TestBuildStateCipher:
    def test_is_none_without_a_state_key(self) -> None:
        assert build_state_cipher(_settings(broker_state_key="")) is None

    def test_exists_for_an_oauth21_direct_entry(self) -> None:
        cipher = build_state_cipher(_settings(identity_providers=[_oauth21_entry()]))

        assert isinstance(cipher, Fernet)

    def test_exists_whenever_a_state_key_is_set(self) -> None:
        """The MCP OAuth bootstrap needs no setting of its own beyond the key."""
        assert isinstance(build_state_cipher(_settings()), Fernet)


class TestBuildBrokerTokenIssuer:
    def test_is_none_without_a_key_and_without_entries_that_need_one(self) -> None:
        settings = _settings(
            identity_providers=[
                KeycloakBrokeredProviderConfig(alias="oidc", targets=["rucio"])
            ]
        )

        assert build_broker_token_issuer(settings) is None

    def test_loads_the_issuer_when_a_key_is_configured(
        self, broker_signing_key_file: Path
    ) -> None:
        settings = _settings(broker_signing_key_file=str(broker_signing_key_file))

        assert isinstance(build_broker_token_issuer(settings), BrokerTokenIssuer)

    def test_refuses_an_entry_that_needs_a_key_when_none_is_configured(self) -> None:
        settings = _settings(
            identity_providers=[
                BrokerIssuedProviderConfig(alias="broker", targets=["docs", "other"])
            ]
        )

        with pytest.raises(
            RuntimeError,
            match=r"BROKER_SIGNING_KEY_FILE is not set\. Affected services: "
            r"docs, other \(broker-issued entry 'broker'\)",
        ):
            build_broker_token_issuer(settings)


class TestStartedResourcesCloseWithTheStack:
    async def test_invalidator_and_cache_janitor_stop_when_the_stack_closes(
        self,
    ) -> None:
        settings = _settings()
        shared_state = InMemorySharedState()
        async with AsyncExitStack() as stack:
            cache = build_credential_cache(
                settings, shared_state, _NoProviders(), stack
            )
            await asyncio.sleep(0)
            assert cache._janitor_task is not None
            assert not cache._janitor_task.done()
            janitor = cache._janitor_task

        assert janitor.done()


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


async def _eventually(condition: Any, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


class TestCredentialRevocationReachesEveryReplica:
    """Two caches built by ``build_credential_cache`` on one store stand in for two replicas."""

    async def test_a_revoke_on_one_replica_drops_the_entry_on_the_other(
        self,
    ) -> None:
        settings = _settings()
        shared_state = InMemorySharedState()
        async with AsyncExitStack() as stack:
            cache_a = build_credential_cache(
                settings, shared_state, _NoProviders(), stack
            )
            cache_b = build_credential_cache(
                settings, shared_state, _NoProviders(), stack
            )
            await _eventually(
                lambda: (
                    len(
                        shared_state._subscribers.get(
                            LIST_CACHE_INVALIDATION_CHANNEL, ()
                        )
                    )
                    == 2
                )
            )
            await cache_a.put("alice", "rucio", _issued("rucio"))
            await cache_b.put("alice", "rucio", _issued("rucio"))
            await cache_b.put("alice", "panda", _issued("panda"))

            await cache_a.revoke("alice", "rucio")

            assert await cache_a.peek("alice", "rucio") is None
            await _eventually(lambda: ("alice", "rucio") not in cache_b._entries)
            assert ("alice", "panda") in cache_b._entries

    async def test_a_failed_publish_still_revokes_locally_and_logs(
        self,
    ) -> None:
        class _PublishFails(InMemorySharedState):
            async def publish(self, channel: str, message: str) -> None:
                raise SharedStateUnavailableError("down")

        settings = _settings()
        async with AsyncExitStack() as stack:
            cache = build_credential_cache(
                settings, _PublishFails(), _NoProviders(), stack
            )
            await cache.put("alice", "rucio", _issued("rucio"))
            with structlog.testing.capture_logs() as logs:
                await cache.revoke("alice", "rucio")
                assert ("alice", "rucio") not in cache._entries
                await _eventually(
                    lambda: any(
                        e["event"] == "list_cache_invalidation.shared_state_unavailable"
                        for e in logs
                    )
                )

        [failure] = [
            e
            for e in logs
            if e["event"] == "list_cache_invalidation.shared_state_unavailable"
        ]
        assert failure["log_level"] == "warning"
        assert (failure["subject"], failure["target"]) == ("alice", "rucio")
        assert "credential" in failure["effect"]


class _NoProviders:
    """A ``BackendProviders`` with nothing registered."""

    def items(self) -> list[tuple[str, Any]]:
        return []

    def values(self) -> list[Any]:
        return []


class TestBuildCredentialProviders:
    def _build(
        self,
        settings: Settings,
        *,
        issuer: Any = None,
        registry: ServiceRegistry | None = None,
        vault_transport: httpx2.MockTransport | None = None,
    ):
        cache = build_credential_cache_for_tests(settings)
        return build_credential_providers(
            settings,
            service_registry=registry if registry is not None else ServiceRegistry(),
            cache=cache,
            issuer=issuer,
            vaults=VaultConnections(httpx2.AsyncClient(transport=vault_transport)),
            http_client=httpx2.AsyncClient(),
        )

    def test_builds_one_provider_per_entry_in_config_order_and_registers_targets(
        self,
    ) -> None:
        settings = _settings(
            identity_providers=[
                KeycloakBrokeredProviderConfig(alias="oidc", targets=["rucio", "ami"]),
                _oauth21_entry(),
            ]
        )

        built = self._build(settings)

        assert list(built.providers) == ["oidc", "backend-as"]
        assert isinstance(built.providers["oidc"], OIDCProvider)
        assert isinstance(built.providers["backend-as"], OAuth21Provider)
        assert list(built.configs) == ["oidc", "backend-as"]
        assert isinstance(built.registry, CredentialRegistry)
        for target, alias in [
            ("rucio", "oidc"),
            ("ami", "oidc"),
            ("backend", "backend-as"),
        ]:
            assert asyncio.run(built.registry.resolve(target)) is built.providers[alias]

    def test_a_broker_issued_entry_needs_the_issuer(
        self, broker_signing_key_file: Path
    ) -> None:
        settings = _settings(
            identity_providers=[
                BrokerIssuedProviderConfig(alias="b", targets=["docs"])
            ],
            broker_signing_key_file=str(broker_signing_key_file),
        )
        issuer = build_broker_token_issuer(settings)

        built = self._build(settings, issuer=issuer)

        assert isinstance(built.providers["b"], BrokerIssuedProvider)

    def test_an_issuer_less_broker_token_entry_is_an_invariant_error(self) -> None:
        settings = _settings(
            identity_providers=[BrokerIssuedProviderConfig(alias="b", targets=["docs"])]
        )

        with pytest.raises(RuntimeError, match="no signing key is configured"):
            self._build(settings)

    def test_an_x509_entry_builds_the_x509_store_it_shares_with_its_provider(
        self, broker_signing_key_file: Path
    ) -> None:
        settings = _settings(
            identity_providers=[
                X509ProviderConfig(
                    voms="atlas",
                    alias="x509",
                    targets=["ami"],
                    service_url="http://v.invalid",
                )
            ],
            broker_signing_key_file=str(broker_signing_key_file),
        )

        built = self._build(settings, issuer=build_broker_token_issuer(settings))

        provider = built.providers["x509"]
        assert isinstance(provider, X509Provider)
        assert isinstance(provider.vault_store, VaultX509Store)
        assert built.link_stores.x509 == {"x509": provider.vault_store}
        assert built.link_stores.krb5 is None
        assert built.link_stores.servicex is None

    async def test_two_x509_entries_keep_separate_records_in_one_vault(
        self, broker_signing_key_file: Path, sa_token_path: Path
    ) -> None:
        """Each x509 entry persists its own passphrase and proxy (issue #761):
        linking the second VO must not overwrite the first one's record."""
        fake_vault = FakeVault()
        settings = _settings(
            identity_providers=[
                _x509_entry("x509-atlas", "atlas", ["ami"]),
                _x509_entry("x509-dune", "dune", ["dune-mcp"]),
            ],
            broker_signing_key_file=str(broker_signing_key_file),
            vault_sa_token_path=str(sa_token_path),
        )
        built = self._build(
            settings,
            issuer=build_broker_token_issuer(settings),
            registry=_x509_registry("ami", "dune-mcp"),
            vault_transport=httpx2.MockTransport(fake_vault.handle),
        )
        atlas = built.providers["x509-atlas"]
        dune = built.providers["x509-dune"]
        assert isinstance(atlas, X509Provider)
        assert isinstance(dune, X509Provider)

        for provider, passphrase in ((atlas, "atlas-pass"), (dune, "dune-pass")):
            await provider.vault_store.store_link(
                "sub-abc",
                passphrase=SecretStr(passphrase),
                unixname="tuser",
                uid=1000,
                gid=1000,
            )

        atlas_link = await atlas.vault_store.get_link("sub-abc")
        dune_link = await dune.vault_store.get_link("sub-abc")
        assert atlas_link is not None
        assert dune_link is not None
        assert atlas_link.passphrase.get_secret_value() == "atlas-pass"
        assert dune_link.passphrase.get_secret_value() == "dune-pass"
        assert sorted(fake_vault.entries) == [
            "mcp/x509/sub-abc/x509/x509-atlas",
            "mcp/x509/sub-abc/x509/x509-dune",
        ]

    @pytest.mark.parametrize(
        ("service_order", "default_alias"),
        [(["ami", "dune-mcp"], "x509-atlas"), (["dune-mcp", "ami"], "x509-dune")],
    )
    async def test_only_the_default_x509_entry_adopts_the_legacy_record(
        self,
        broker_signing_key_file: Path,
        sa_token_path: Path,
        service_order: list[str],
        default_alias: str,
    ) -> None:
        """The default entry is the one serving the first auth_type: x509
        service, as resolve_x509_provider picks it; only it adopts the record
        stored before records were keyed by entry."""
        fake_vault = FakeVault()
        fake_vault.entries["mcp/x509/sub-abc/x509"] = {
            "data": {"unixname": "tuser", "uid": 1000, "gid": 1000},
            "version": 1,
        }
        settings = _settings(
            identity_providers=[
                _x509_entry("x509-atlas", "atlas", ["ami"]),
                _x509_entry("x509-dune", "dune", ["dune-mcp"]),
            ],
            broker_signing_key_file=str(broker_signing_key_file),
            vault_sa_token_path=str(sa_token_path),
        )
        built = self._build(
            settings,
            issuer=build_broker_token_issuer(settings),
            registry=_x509_registry(*service_order),
            vault_transport=httpx2.MockTransport(fake_vault.handle),
        )
        default = await resolve_x509_provider(built.registry, service_order)
        assert default is built.providers[default_alias]
        other_alias = next(alias for alias in built.providers if alias != default_alias)
        other = built.providers[other_alias]
        assert isinstance(other, X509Provider)

        assert await other.vault_store.get("sub-abc") is None
        assert await default.vault_store.get("sub-abc") is not None
        assert list(fake_vault.entries) == [f"mcp/x509/sub-abc/x509/{default_alias}"]

    def test_no_link_store_is_built_without_an_entry_that_needs_one(self) -> None:
        built = self._build(_settings())

        assert built.link_stores == VaultLinkStores()

    def test_no_token_store_is_built_without_an_oauth21_entry(self) -> None:
        assert self._build(_settings()).oauth21_token_store is None

    @pytest.mark.parametrize(
        ("backend", "expected"),
        [("in_memory", InMemoryTokenStore), ("vault", VaultTokenStore)],
    )
    def test_an_oauth21_entry_builds_the_token_store_its_backend_selects(
        self, backend: str, expected: type
    ) -> None:
        settings = _settings(
            identity_providers=[_oauth21_entry()], token_store_backend=backend
        )

        built = self._build(settings)

        assert isinstance(built.oauth21_token_store, expected)


def build_credential_cache_for_tests(settings: Settings) -> Any:
    return CredentialCache(
        max_failed_unlocks=settings.credential_unlock_max_failures,
        unlock_window_seconds=settings.credential_unlock_window_seconds,
        shared_state=InMemorySharedState(),
    )


class TestResolveX509Provider:
    async def test_is_none_without_x509_targets(self) -> None:
        assert await resolve_x509_provider(CredentialRegistry(), []) is None

    async def test_returns_the_provider_of_the_first_target(
        self, broker_signing_key_file: Path
    ) -> None:
        settings = _settings(
            identity_providers=[
                X509ProviderConfig(
                    voms="atlas",
                    alias="x509",
                    targets=["ami", "ami2"],
                    service_url="http://v.invalid",
                )
            ],
            broker_signing_key_file=str(broker_signing_key_file),
        )
        built = build_credential_providers(
            settings,
            service_registry=ServiceRegistry(),
            cache=build_credential_cache_for_tests(settings),
            issuer=build_broker_token_issuer(settings),
            vaults=VaultConnections(httpx2.AsyncClient()),
            http_client=httpx2.AsyncClient(),
        )

        resolved = await resolve_x509_provider(built.registry, ["ami", "ami2"])

        assert resolved is built.providers["x509"]

    async def test_a_non_x509_provider_for_an_x509_target_is_a_type_error(self) -> None:
        settings = _settings(
            identity_providers=[
                KeycloakBrokeredProviderConfig(alias="oidc", targets=["ami"])
            ]
        )
        built = build_credential_providers(
            settings,
            service_registry=ServiceRegistry(),
            cache=build_credential_cache_for_tests(settings),
            issuer=None,
            vaults=VaultConnections(httpx2.AsyncClient()),
            http_client=httpx2.AsyncClient(),
        )

        with pytest.raises(TypeError, match="not X509Provider"):
            await resolve_x509_provider(built.registry, ["ami"])
