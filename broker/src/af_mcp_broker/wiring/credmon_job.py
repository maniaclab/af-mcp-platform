"""``af-mcp-broker credmon sync``: one HTCondor credmon cycle (docs/credmon.md, issue #663).

Run by the chart's credmon-sync CronJob with the broker's settings the
storer reads (the chart's af-mcp-platform.broker.credmonSyncEnv). It builds the storer from ``Settings`` with the builders the broker's
lifespan uses (so it stores the same kinds for the same users), runs one
``timer`` cycle and exits. The cycle takes the credmon lease in Vault, the
same lease ``POST /v1/admin/credmon/sync`` takes on a broker replica, so a
manual and a scheduled cycle never overlap; it writes the status record the
admin page reads.

Exit codes: 0 when the cycle succeeded or partly succeeded, or another run
held the lease; 1 when the cycle failed or could not start; 2 when credmon
is not enabled.
"""

from __future__ import annotations

from contextlib import AsyncExitStack
from typing import TYPE_CHECKING

import structlog

from af_mcp_broker.credentials.cache import CredentialCache
from af_mcp_broker.credmon.guidance import PROVIDER_TYPE_KIND
from af_mcp_broker.wiring.credentials import (
    build_broker_token_issuer,
    build_credential_providers,
)
from af_mcp_broker.wiring.http_client import build_http_client
from af_mcp_broker.wiring.identity import build_principal_cache
from af_mcp_broker.wiring.lifecycle import build_credmon_service
from af_mcp_broker.wiring.services import build_identity_targets, build_service_catalog
from af_mcp_broker.wiring.vault import build_vault_connections

if TYPE_CHECKING:
    from af_mcp_broker.config import Settings
    from af_mcp_broker.credmon.sync import CredmonSyncService

log = structlog.get_logger(__name__)


async def _build_credmon_sync(
    settings: Settings, stack: AsyncExitStack
) -> CredmonSyncService:
    """Build the credmon sync service the way the broker's lifespan does, from the pieces the storer reads."""
    http_client = build_http_client(stack)
    catalog = build_service_catalog(settings)
    targets = build_identity_targets(settings, catalog.services)
    vaults = await build_vault_connections(settings, http_client)
    issuer = build_broker_token_issuer(settings)
    # The storer only asks each provider whether a user is linked: it never
    # caches, unlocks or revokes a credential, so the cache needs no shared
    # state, janitor or listing invalidation. It asks only the credmon kinds'
    # providers, so only those are built: the others' settings (an
    # oauth21-direct client secret) stay out of the job's environment.
    credmon_entries = [
        cfg for cfg in settings.identity_providers if cfg.type in PROVIDER_TYPE_KIND
    ]
    providers = build_credential_providers(
        settings.model_copy(update={"identity_providers": credmon_entries}),
        service_registry=catalog.service_registry,
        cache=CredentialCache(),
        issuer=issuer,
        vaults=vaults,
        http_client=http_client,
    )
    credmon_sync = await build_credmon_service(
        settings,
        targets=targets,
        credential_registry=providers.registry,
        policy=catalog.entitlement_policy,
        service_registry=catalog.service_registry,
        issuer=issuer,
        link_stores=providers.link_stores,
        vaults=vaults,
        principal_cache=build_principal_cache(
            settings, vaults, http_client, dev_bypass_active=False
        ),
        http_client=http_client,
    )
    if credmon_sync is None:
        # run_credmon_sync refuses before building when credmon is off.
        raise RuntimeError("credmon is not enabled")
    return credmon_sync


async def run_credmon_sync(settings: Settings) -> int:
    """Run one scheduled credmon cycle; return the process exit code."""
    if settings.credmon_api is None:
        log.error(
            "credmon_sync.refused",
            reason="credmon_disabled",
            detail="CREDMON_ENABLED is not set: there is nothing to sync.",
        )
        return 2
    try:
        async with AsyncExitStack() as stack:
            credmon_sync = await _build_credmon_sync(settings, stack)
            status = await credmon_sync.run("timer")
    except Exception:
        # The cycle itself records and logs its own failure; this is the
        # wiring, the lease or the status record (Vault down, a missing
        # grant, an unreadable token file).
        log.exception("credmon_sync.failed", trigger="timer")
        return 1
    if status is None:
        log.info("credmon_sync.skipped", reason="lease_held", trigger="timer")
        return 0
    return 1 if status["outcome"] == "failed" else 0
