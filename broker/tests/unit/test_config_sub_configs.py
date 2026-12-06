"""The typed sub-configs ``Settings`` derives from its flat env-shaped fields."""

from __future__ import annotations

import pytest

from af_mcp_broker.config import (
    CredmonApiConfig,
    InMemoryBackendConfig,
    InMemoryMaintenanceStoreConfig,
    InMemoryUsageStoreConfig,
    PostgresConfig,
    PostgresMaintenanceStoreConfig,
    PostgresUsageStoreConfig,
    Settings,
    VaultBackendConfig,
    VaultConfig,
    VaultMaintenanceStoreConfig,
)

_VAULT = {
    "vault_addr": "https://vault.example",
    "vault_auth_role": "af-mcp-broker",
    "vault_kv_root": "mcp",
}


class TestVaultConfig:
    def test_absent_when_no_subsystem_uses_vault(self) -> None:
        assert Settings(_env_file=None).vault is None

    def test_carries_the_connection_settings_when_a_backend_selects_vault(self) -> None:
        settings = Settings(
            _env_file=None,
            token_registry_backend="vault",
            vault_auth_mount="k8s",
            vault_kv_mount="kv",
            vault_sa_token_path="/sa/token",
            **_VAULT,
        )

        assert settings.vault == VaultConfig(
            addr="https://vault.example",
            auth_mount="k8s",
            auth_role="af-mcp-broker",
            kv_mount="kv",
            sa_token_path="/sa/token",
        )


class TestVaultConnection:
    def test_carries_the_flat_connection_settings(self) -> None:
        settings = Settings(_env_file=None, token_store_backend="vault", **_VAULT)

        assert settings.vault_connection == settings.vault

    def test_is_refused_when_the_connection_settings_are_unset(self) -> None:
        with pytest.raises(ValueError, match="addr"):
            _ = Settings(_env_file=None).vault_connection


class TestCredmonApiConfig:
    def test_absent_when_credmon_is_disabled(self) -> None:
        assert Settings(_env_file=None).credmon_api is None

    def test_carries_the_api_settings_when_credmon_is_enabled(self) -> None:
        settings = Settings(
            _env_file=None,
            credmon_enabled=True,
            credmon_htcondor_api_url="https://htcondor-api.example",
            credmon_htcondor_api_token_file="/token",
            credmon_user_domain="af.example.org",
            token_store_backend="vault",
            **_VAULT,
        )

        api = settings.credmon_api
        assert isinstance(api, CredmonApiConfig)
        assert str(api.url) == "https://htcondor-api.example/"
        assert api.token_file == "/token"
        assert api.user_domain == "af.example.org"
        assert api.vault == settings.vault

    def test_enabled_without_vault_fails_boot(self) -> None:
        with pytest.raises(ValueError, match=r"CREDMON_ENABLED.*Vault"):
            Settings(
                _env_file=None,
                credmon_enabled=True,
                credmon_htcondor_api_url="https://htcondor-api.example",
                credmon_htcondor_api_token_file="/token",
                credmon_user_domain="af.example.org",
            )


class TestUsageStoreConfig:
    def test_in_memory_by_default(self) -> None:
        assert isinstance(
            Settings(_env_file=None).usage_store, InMemoryUsageStoreConfig
        )

    def test_postgres_is_selected_by_its_backend(self) -> None:
        settings = Settings(
            _env_file=None,
            usage_store_backend="postgres",
            postgres_dsn="postgresql://u:p@h/db",
        )

        assert isinstance(settings.usage_store, PostgresUsageStoreConfig)


class TestPostgresConfig:
    """The platform database's one connection pool (issue #670)."""

    def test_absent_when_no_feature_keeps_state_in_postgres(self) -> None:
        settings = Settings(_env_file=None, postgres_dsn="postgresql://u:p@h/db")

        assert settings.postgres is None

    @pytest.mark.parametrize(
        "feature",
        [
            {"usage_store_backend": "postgres"},
            {"maintenance_mode_backend": "postgres"},
            {"feedback_enabled": True},
        ],
    )
    def test_carries_the_dsn_and_pool_size_when_a_feature_needs_it(
        self, feature: dict[str, object]
    ) -> None:
        settings = Settings(
            _env_file=None, postgres_dsn="postgresql://u:p@h/db", **feature
        )

        postgres = settings.postgres
        assert isinstance(postgres, PostgresConfig)
        assert postgres.dsn.get_secret_value() == "postgresql://u:p@h/db"
        assert postgres.pool_max_size == 10

    def test_the_pool_size_parses_from_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("POSTGRES_POOL_MAX_SIZE", "3")

        settings = Settings(
            _env_file=None,
            usage_store_backend="postgres",
            postgres_dsn="postgresql://u:p@h/db",
        )

        assert settings.postgres_pool_max_size == 3
        assert settings.postgres is not None
        assert settings.postgres.pool_max_size == 3

    @pytest.mark.parametrize("size", [0, -1])
    def test_a_pool_smaller_than_one_connection_is_refused(self, size: int) -> None:
        with pytest.raises(ValueError, match="postgres_pool_max_size"):
            Settings(_env_file=None, postgres_pool_max_size=size)


@pytest.mark.parametrize(
    ("selector", "property_name"),
    [
        ("token_store_backend", "token_store"),
        ("token_registry_backend", "token_registry"),
        ("principal_cache_backend", "principal_cache"),
    ],
)
class TestVaultSelectableBackendConfig:
    def test_in_memory_by_default(self, selector: str, property_name: str) -> None:
        assert isinstance(
            getattr(Settings(_env_file=None), property_name), InMemoryBackendConfig
        )

    def test_vault_carries_the_vault_connection(
        self, selector: str, property_name: str
    ) -> None:
        settings = Settings(_env_file=None, **{selector: "vault"}, **_VAULT)

        backend = getattr(settings, property_name)
        assert isinstance(backend, VaultBackendConfig)
        assert backend.vault == settings.vault

    def test_vault_without_connection_settings_fails_boot(
        self, selector: str, property_name: str
    ) -> None:
        with pytest.raises(ValueError, match="VAULT_ADDR"):
            Settings(_env_file=None, **{selector: "vault"})


class TestMaintenanceStoreConfig:
    def test_in_memory_by_default(self) -> None:
        assert isinstance(
            Settings(_env_file=None).maintenance_store, InMemoryMaintenanceStoreConfig
        )

    def test_vault_carries_the_vault_connection(self) -> None:
        settings = Settings(_env_file=None, maintenance_mode_backend="vault", **_VAULT)

        store = settings.maintenance_store
        assert isinstance(store, VaultMaintenanceStoreConfig)
        assert store.vault == settings.vault

    def test_postgres_is_selected_by_its_backend(self) -> None:
        settings = Settings(
            _env_file=None,
            maintenance_mode_backend="postgres",
            postgres_dsn="postgresql://u/db",
        )

        assert isinstance(settings.maintenance_store, PostgresMaintenanceStoreConfig)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"usage_store_backend": "postgres"},
        {"maintenance_mode_backend": "postgres"},
        {"feedback_enabled": True},
        {"credmon_enabled": True},
    ],
)
def test_a_selected_feature_without_its_settings_is_refused_at_construction(
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match="must be set"):
        Settings(_env_file=None, **kwargs)
