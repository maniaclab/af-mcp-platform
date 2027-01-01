"""``af-mcp-broker offboarding sweep``: one offboarding pass (offboarding/, issue #751).

Run by the chart's offboarding CronJob with only the settings the pass reads:
the Vault connection and store backends (``PRINCIPAL_CACHE_BACKEND``
included), ``IDENTITY_PROVIDERS`` (which
stores exist, and each oauth21-direct entry's revocation endpoint and client
credentials), the Keycloak admin client the directory answers through,
``ACCESS_GROUPS`` and the ``OFFBOARDING_*`` settings. It builds no credential
provider that signs broker identity tokens, so it never needs the signing key.

A store kept in memory lives in the broker process, out of this job's reach:
the pass skips it (``offboarding.store_skipped``).

Exit codes: 0 when the pass completed; 1 when it could not run or a removal
failed; 2 when the deployment has no Vault-backed store or no directory.
"""

from __future__ import annotations

from contextlib import AsyncExitStack
from typing import TYPE_CHECKING

import structlog

from af_mcp_broker.client_authorizations import VaultClientAuthorizationBackend
from af_mcp_broker.config import (
    KrbTokenProviderConfig,
    OAuth21DirectProviderConfig,
    ServiceXTokenProviderConfig,
    VaultBackendConfig,
    X509ProviderConfig,
)
from af_mcp_broker.credentials.stores import ProviderStores
from af_mcp_broker.credentials.vault import VaultTokenStore
from af_mcp_broker.offboarding.sweep import (
    GoneSinceRecord,
    OffboardingStores,
    OffboardingSweep,
)
from af_mcp_broker.principal_cache import VaultPrincipalCacheBackend
from af_mcp_broker.principal_directory import KeycloakPrincipalDirectory
from af_mcp_broker.token_registry import TokenRegistry, VaultTokenRegistryBackend
from af_mcp_broker.wiring.credentials import build_oauth21_provider
from af_mcp_broker.wiring.http_client import build_http_client
from af_mcp_broker.wiring.vault import build_vault_connections

if TYPE_CHECKING:
    import httpx2

    from af_mcp_broker.config import Settings
    from af_mcp_broker.credentials.oauth21 import OAuth21Provider
    from af_mcp_broker.vault_kv import VaultConnections

log = structlog.get_logger(__name__)


def _has_entry(settings: Settings, kind: type) -> bool:
    return any(isinstance(cfg, kind) for cfg in settings.identity_providers)


def _build_stores(
    settings: Settings, vaults: VaultConnections, http_client: httpx2.AsyncClient
) -> OffboardingStores:
    """Build the Vault-backed stores of this deployment; one kept in memory is skipped and logged."""
    vault_kv = vaults.connect(settings.vault_connection)
    kv_paths = settings.vault_kv_paths
    provider_stores = ProviderStores(settings, vaults)

    token_store: VaultTokenStore | None = None
    oauth21: dict[str, OAuth21Provider] = {}
    if isinstance(settings.token_store, VaultBackendConfig):
        token_store = VaultTokenStore(vault_kv=vault_kv, kv_path_prefix=kv_paths.tokens)
        for cfg in settings.identity_providers:
            if isinstance(cfg, OAuth21DirectProviderConfig):
                oauth21[cfg.alias] = build_oauth21_provider(
                    cfg, settings, token_store, http_client
                )
    else:
        log.info("offboarding.store_skipped", store="tokens", reason="in_memory")

    token_registry: TokenRegistry | None = None
    client_authorizations: VaultClientAuthorizationBackend | None = None
    if isinstance(settings.token_registry, VaultBackendConfig):
        token_registry = TokenRegistry(
            VaultTokenRegistryBackend(
                vault_kv=vault_kv, kv_path_prefix=kv_paths.token_registry
            )
        )
        client_authorizations = VaultClientAuthorizationBackend(
            vault_kv=vault_kv, kv_path_prefix=kv_paths.client_authorizations
        )
    else:
        log.info(
            "offboarding.store_skipped", store="token-registry", reason="in_memory"
        )
        log.info(
            "offboarding.store_skipped",
            store="client-authorizations",
            reason="in_memory",
        )

    principal_cache: VaultPrincipalCacheBackend | None = None
    if isinstance(settings.principal_cache, VaultBackendConfig):
        principal_cache = VaultPrincipalCacheBackend(
            vault_kv=vault_kv, kv_path_prefix=kv_paths.principal_cache
        )
    else:
        log.info(
            "offboarding.store_skipped", store="principal-cache", reason="in_memory"
        )

    return OffboardingStores(
        vault_kv=vault_kv,
        kv_paths=kv_paths,
        oauth21=oauth21,
        token_store=token_store,
        # Every entry's store removes the record stored without an alias: the
        # job has no service registry to tell which entry is the default, and
        # it only deletes, so no store moves a record here.
        x509={
            cfg.alias: provider_stores.x509(cfg.alias, adopts_legacy_record=True)
            for cfg in settings.identity_providers
            if isinstance(cfg, X509ProviderConfig)
        },
        krb5=provider_stores.krb5()
        if _has_entry(settings, KrbTokenProviderConfig)
        else None,
        servicex=provider_stores.servicex()
        if _has_entry(settings, ServiceXTokenProviderConfig)
        else None,
        token_registry=token_registry,
        client_authorizations=client_authorizations,
        principal_cache=principal_cache,
    )


def _refusal(settings: Settings) -> tuple[str, str] | None:
    """Why this deployment has nothing for the pass to do, or None when it can run."""
    if settings.vault is None:
        return (
            "vault_not_configured",
            "No store is kept in Vault: an in-memory store lives in the broker "
            "process, out of this job's reach.",
        )
    if not (
        settings.keycloak_admin_client_id
        and settings.keycloak_admin_client_secret.get_secret_value()
    ):
        return (
            "directory_not_configured",
            "KEYCLOAK_ADMIN_CLIENT_ID/KEYCLOAK_ADMIN_CLIENT_SECRET are unset: "
            "without the directory no departure can be seen.",
        )
    return None


async def run_offboarding_sweep(settings: Settings) -> int:
    """Run one offboarding pass; return the process exit code."""
    refusal = _refusal(settings)
    if refusal is not None:
        reason, detail = refusal
        log.error("offboarding.refused", reason=reason, detail=detail)
        return 2
    try:
        async with AsyncExitStack() as stack:
            http_client = build_http_client(stack)
            vaults = await build_vault_connections(settings, http_client)
            sweep = OffboardingSweep(
                stores=_build_stores(settings, vaults, http_client),
                directory=KeycloakPrincipalDirectory(
                    settings,
                    settings.keycloak_admin_client_id,
                    settings.keycloak_admin_client_secret.get_secret_value(),
                    http_client,
                ),
                record=GoneSinceRecord(
                    vaults.connect(settings.vault_connection),
                    kv_path_prefix=settings.vault_kv_paths.offboarding,
                ),
                settings=settings,
            )
            report = await sweep.run()
    except Exception:
        # The stores could not be listed, the record not read or written
        # (Vault down, a missing grant), or the wiring failed.
        log.exception("offboarding.failed")
        return 1
    return 1 if report.failed else 0
