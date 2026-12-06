"""Build the credmon sync service from Settings and the broker's already-wired subsystems (called from app.py's lifespan and the credmon-sync job, wiring/credmon_job.py)."""

from __future__ import annotations

import os
import socket
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import structlog

from af_mcp_broker.authorization import get_principal_permissions, is_platform_member
from af_mcp_broker.credmon.guidance import wired_kinds
from af_mcp_broker.credmon.htcondor_api import HTCondorApiCredentialStore
from af_mcp_broker.credmon.storer import CredmonKind, CredmonStorer
from af_mcp_broker.credmon.sync import CredmonSyncService
from af_mcp_broker.credmon.vault import (
    VaultCredmonSyncState,
    VaultStoredCredentialLedger,
    VaultSubjectSource,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    import httpx2

    from af_mcp_broker.authorization import EntitlementPolicy
    from af_mcp_broker.config import CredmonApiConfig, Settings
    from af_mcp_broker.credentials.base import CredentialRegistry
    from af_mcp_broker.credentials.broker_issued import BrokerTokenIssuer
    from af_mcp_broker.principal import Principal
    from af_mcp_broker.principal_cache import PrincipalCache
    from af_mcp_broker.service_registry import ServiceRegistry, ServiceSpec
    from af_mcp_broker.vault_kv import VaultConnections

log = structlog.get_logger(__name__)

# The per-cycle lease only has to outlive one cycle; a crashed holder (a
# replica's manual run or the credmon-sync job) frees it for the next run
# within this window. The chart's job deadline (activeDeadlineSeconds) is the
# same.
_LEASE_TTL_SECONDS = 600.0
# How often each replica reads the status record to publish it on its gauges.
_POLL_SECONDS = 60.0


def credmon_entitlement(
    settings: Settings, policy: EntitlementPolicy, service: ServiceSpec | None
) -> Callable[[Principal], bool]:
    """Return the access check a user must pass for the storer to hold a credential of a kind for them.

    The user must be a platform member (``is_platform_member``, the
    predicate ``identity.require_platform_member`` enforces on every
    request) and hold a permission *service* -- the kind's first target --
    can require (``ServiceSpec.holds_any_required_permission``, the catalog's
    rule). A target with no entry in the service registry has no
    permission gate of its own.
    """

    def _is_entitled(principal: Principal) -> bool:
        if not is_platform_member(principal, settings):
            return False
        if service is None:
            return True
        return service.holds_any_required_permission(
            get_principal_permissions(principal, policy)
        )

    return _is_entitled


async def build_credmon_sync(
    settings: Settings,
    api: CredmonApiConfig,
    *,
    issuer: BrokerTokenIssuer | None,
    credential_registry: CredentialRegistry,
    policy: EntitlementPolicy,
    service_registry: ServiceRegistry,
    targets_by_kind: Mapping[str, Sequence[str]],
    store_prefixes: Mapping[str, str],
    vaults: VaultConnections,
    principal_cache: PrincipalCache | None,
    http_client: httpx2.AsyncClient,
) -> CredmonSyncService:
    """Wire a ``CredmonSyncService`` for every requested kind that has an identity provider configured.

    *targets_by_kind* is each kind's configured targets (app.py's
    ``x509_targets``/``krb5_targets``/``servicex_targets``); the first one
    supplies the provider whose ``is_linked`` the storer asks -- the same
    default the redeem endpoints map the credmon audience to -- and the
    service in *service_registry* whose permission a user must hold
    (``credmon_entitlement``). *store_prefixes*
    holds the Vault KV prefix of each kind's per-user store that is actually
    wired (a kind with no identity_providers entry has none and so is never
    enumerated).

    Raises RuntimeError on anything that would make every cycle fail, so the
    broker refuses to boot instead of reporting healthy with a dead sync.
    """
    if issuer is None:
        raise RuntimeError(
            "CREDMON_ENABLED requires BROKER_SIGNING_KEY_FILE: credmon top "
            "tokens are AF Broker Identity Tokens."
        )
    if principal_cache is None:
        raise RuntimeError(
            "CREDMON_ENABLED requires the Keycloak principal directory: credd "
            "stores credentials per POSIX unixname, resolved from it."
        )
    vault_kv = vaults.connect(api.vault)
    token_file = Path(api.token_file)
    try:
        # Checked once here so a missing mount refuses to boot; the client
        # itself re-reads the file on every store, so rotation needs no
        # restart.
        await anyio.Path(token_file).read_text()
    except OSError as exc:
        raise RuntimeError(
            f"CREDMON_HTCONDOR_API_TOKEN_FILE could not be read: {api.token_file}"
        ) from exc

    wired = wired_kinds(settings, targets_by_kind)
    for kind in settings.credmon_kinds:
        if kind not in wired:
            log.warning("credmon.kind_not_configured", kind=kind)
    kinds: list[CredmonKind] = []
    for kind in wired:
        target = targets_by_kind[kind][0]
        provider = await credential_registry.resolve(target)
        kinds.append(
            CredmonKind(
                kind,
                provider.is_linked,
                credmon_entitlement(settings, policy, service_registry.get(target)),
            )
        )

    storer = CredmonStorer(
        issuer=issuer,
        kinds=kinds,
        subjects=VaultSubjectSource(vault_kv, prefixes=store_prefixes),
        principal_cache=principal_cache,
        client=HTCondorApiCredentialStore(
            api_url=str(api.url),
            token_file=token_file,
            http_client=http_client,
        ),
        ledger=VaultStoredCredentialLedger(
            vault_kv, kv_path_prefix=settings.vault_kv_paths.credmon_state
        ),
        audience_prefix=settings.credmon_audience_prefix,
        service_prefix=settings.credmon_service_prefix,
        top_token_ttl_seconds=settings.credmon_top_token_ttl_seconds,
        user_domain=api.user_domain,
    )
    log.info(
        "credmon.wired",
        kinds=[k.name for k in kinds],
        interval_seconds=settings.credmon_sync_interval_seconds,
    )
    return CredmonSyncService(
        storer=storer,
        state=VaultCredmonSyncState(
            vault_kv, kv_path_prefix=settings.vault_kv_paths.credmon_state
        ),
        holder=f"{socket.gethostname()}:{os.getpid()}",
        interval_seconds=float(settings.credmon_sync_interval_seconds),
        lease_ttl_seconds=_LEASE_TTL_SECONDS,
        poll_seconds=_POLL_SECONDS,
    )
