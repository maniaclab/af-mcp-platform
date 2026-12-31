"""Builders for the resources that run for the process lifetime.

Each one starts its resource and registers the matching close on the caller's
``AsyncExitStack``, so the lifespan tears everything down in reverse build
order -- including when a later builder raises partway through startup.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog
from prometheus_client import start_http_server

from af_mcp_broker._version import version as __version__
from af_mcp_broker.credmon.factory import build_credmon_sync
from af_mcp_broker.errors import require
from af_mcp_broker.feedback import FeedbackNotify, FeedbackService
from af_mcp_broker.feedback.store import PostgresFeedbackStore
from af_mcp_broker.identity import get_jwks
from af_mcp_broker.maintenance.store import build_maintenance_store
from af_mcp_broker.metering import build_metering_backend
from af_mcp_broker.notifications.delivery import NotificationWorker, Notifier
from af_mcp_broker.notifications.store import PostgresNotificationStore
from af_mcp_broker.shared_state import build_shared_state
from af_mcp_broker.usage.factory import build_usage_store

if TYPE_CHECKING:
    from contextlib import AsyncExitStack

    import asyncpg
    import httpx2

    from af_mcp_broker.authorization import EntitlementPolicy
    from af_mcp_broker.config import Settings
    from af_mcp_broker.credentials import BrokerTokenIssuer, CredentialRegistry
    from af_mcp_broker.credentials.stores import VaultLinkStores
    from af_mcp_broker.credmon.sync import CredmonSyncService
    from af_mcp_broker.maintenance import MaintenanceModeStore
    from af_mcp_broker.metering import MeteringBackend
    from af_mcp_broker.principal_cache import PrincipalCache
    from af_mcp_broker.service_registry import ServiceRegistry
    from af_mcp_broker.shared_state import SharedState
    from af_mcp_broker.usage import UsageStore
    from af_mcp_broker.vault_kv import VaultConnections
    from af_mcp_broker.wiring.services import IdentityTargets

logger = structlog.get_logger(__name__)


def open_shared_state(settings: Settings, stack: AsyncExitStack) -> SharedState:
    """Build the cross-replica shared state (shared_state.py) and register its close on *stack*.

    The Settings validator has already refused more than one replica without
    a store unless the operator opted into per-replica state.
    """
    shared_state = build_shared_state(
        settings.shared_state_url, key_prefix=settings.shared_state_key_prefix
    )
    stack.push_async_callback(shared_state.close)
    return shared_state


async def start_maintenance_store(
    settings: Settings,
    vaults: VaultConnections,
    pool: asyncpg.Pool | None,
) -> MaintenanceModeStore:
    """Build and start the process-wide maintenance-mode store (maintenance/store.py), on the platform database's *pool* when it is the postgres backend.

    The store has nothing of its own to close: the postgres backend runs on
    *pool*, which its opener closes after every store.
    """
    store = build_maintenance_store(settings, vaults, pool)
    await store.start()
    return store


async def start_notifications(
    settings: Settings,
    pool: asyncpg.Pool | None,
    http_client: httpx2.AsyncClient,
    stack: AsyncExitStack,
    *,
    poll_interval_seconds: float = 5.0,
) -> PostgresNotificationStore | None:
    """Start the notification outbox's store (notifications/store.py) on the platform database's *pool* and this replica's delivery worker, and register the worker's stop on *stack*; None when no NOTIFICATION_CHANNELS are defined.

    Started whatever FEEDBACK_ENABLED says: the feedback inbox and the daily
    report are two senders, and the report's job pod has no worker of its
    own. Started before the inbox, whose announcements go into the table it
    creates. The worker stops before the pool closes, and both before the
    HTTP client the worker posts with.
    """
    if not settings.notification_channels:
        return None
    store = PostgresNotificationStore(
        require(pool, "defined channels need Postgres, so the platform pool is open")
    )
    await store.start()
    worker = NotificationWorker(
        store.outbox(),
        {channel.name: channel for channel in settings.notification_channels},
        http_client,
        poll_interval_seconds=poll_interval_seconds,
    )
    worker.start()
    stack.push_async_callback(worker.stop)
    return store


async def start_feedback_service(
    settings: Settings,
    policy: EntitlementPolicy,
    service_registry: ServiceRegistry,
    shared_state: SharedState,
    notifications: PostgresNotificationStore | None,
    pool: asyncpg.Pool | None,
    usage_store: UsageStore,
) -> FeedbackService | None:
    """Start the feedback inbox's store (feedback/) on the platform database's *pool*; None unless FEEDBACK_ENABLED.

    Reached only from the tool-call path and the /v1 routes, both stopped
    before shutdown closes the pool. A new report's announcements are written on
    the inbox's own connection, in the report's transaction, to the outbox
    *notifications* created in the same database (start_notifications). A
    submitted report's cited audit_ids are resolved in *usage_store*.
    """
    if not settings.feedback_enabled:
        return None
    store = PostgresFeedbackStore(
        require(pool, "the feedback inbox needs Postgres, so the platform pool is open")
    )
    await store.start()
    notify = None
    if settings.feedback_notify_channels:
        require(
            notifications,
            "FEEDBACK_NOTIFY_CHANNELS names only defined channels, so the "
            "notification store started",
        )
        notify = FeedbackNotify(
            notifier=Notifier(
                {channel.name: channel for channel in settings.notification_channels}
            ),
            channels=tuple(settings.feedback_notify_channels),
            events=frozenset(settings.feedback_notify_events),
            portal_url=settings.portal_url,
            include_reporter=settings.feedback_notify_include_reporter,
        )
    return FeedbackService(
        store,
        policy,
        shared_state,
        broker_version=__version__,
        service_names=frozenset(spec.name for spec in service_registry.all_services()),
        submit_interval_seconds=settings.feedback_submit_interval_seconds,
        usage_store=usage_store,
        notify=notify,
    )


async def start_usage_store(
    settings: Settings, pool: asyncpg.Pool | None, stack: AsyncExitStack
) -> UsageStore:
    """Start the per-user usage store (usage/), on the platform database's *pool* when it is the postgres backend, and register its close on *stack*.

    Started BEFORE the metering pipeline so no record the worker processes can
    miss the store, and closed only after the pipeline drains: drained records
    are still being accounted right up to the last audit write. The pool,
    opened before it, closes after it.
    """
    usage_store = build_usage_store(settings, pool)
    await usage_store.start()
    stack.push_async_callback(usage_store.aclose)
    return usage_store


async def start_metering_pipeline(
    settings: Settings, usage_store: UsageStore, stack: AsyncExitStack
) -> MeteringBackend:
    """Start the metering backend (metering.py), feeding *usage_store*, and register its drain on *stack*.

    With the default ``in_process`` backend, success/error audit records are
    measured and written by a background worker so tool calls never wait on
    measurement or audit I/O. The drain keeps audit lines from being lost on a
    graceful stop, so it must run before the audit output is closed.
    """
    backend = build_metering_backend(settings, usage_store)
    await backend.start()
    stack.push_async_callback(backend.aclose)
    return backend


def start_metrics_server(settings: Settings, stack: AsyncExitStack) -> int | None:
    """Serve ``/metrics`` on its own port and register the server's shutdown on *stack*; return the bound port, or None when disabled.

    ``/metrics`` lives on its own port (chart NetworkPolicy allows Prometheus
    only there), served by prometheus_client's thread so the single uvicorn
    worker owns the process-wide registry.
    """
    if settings.metrics_port < 0:
        return None
    metrics_server, _ = start_http_server(settings.metrics_port)
    stack.callback(metrics_server.shutdown)
    stack.callback(metrics_server.server_close)
    logger.info("metrics.server_started", port=metrics_server.server_port)
    return int(metrics_server.server_port)


async def build_credmon_service(
    settings: Settings,
    *,
    targets: IdentityTargets,
    credential_registry: CredentialRegistry,
    policy: EntitlementPolicy,
    service_registry: ServiceRegistry,
    issuer: BrokerTokenIssuer | None,
    link_stores: VaultLinkStores,
    vaults: VaultConnections,
    principal_cache: PrincipalCache | None,
    http_client: httpx2.AsyncClient,
) -> CredmonSyncService | None:
    """Build the HTCondor credmon storer (docs/credmon.md), or return None when it is disabled.

    Built for the kinds whose identity provider (and, for enumeration, Vault
    store) is actually wired. The broker replicas and the credmon-sync job
    (wiring/credmon_job.py) both build it here, so a manual and a scheduled
    cycle store the same kinds.
    """
    api = settings.credmon_api
    if api is None:
        return None
    return await build_credmon_sync(
        settings,
        api,
        issuer=issuer,
        credential_registry=credential_registry,
        policy=policy,
        service_registry=service_registry,
        targets_by_kind=targets.targets_by_kind,
        store_prefixes={
            kind: prefix
            for kind, wired, prefix in (
                ("x509", bool(link_stores.x509), settings.vault_kv_paths.x509),
                ("krb5", link_stores.krb5 is not None, settings.vault_kv_paths.krb5),
                (
                    "servicex",
                    link_stores.servicex is not None,
                    settings.vault_kv_paths.servicex,
                ),
            )
            if wired
        },
        vaults=vaults,
        principal_cache=principal_cache,
        http_client=http_client,
    )


def start_credmon_status_publisher(
    credmon_sync: CredmonSyncService | None, stack: AsyncExitStack
) -> None:
    """Start publishing the credmon status record on this replica's gauges (CredmonSyncService.publish_status), and register its stop on *stack*; a no-op when credmon is disabled.

    The replica only reads the record: the credmon-sync CronJob runs the
    scheduled cycles.
    """
    if credmon_sync is None:
        return
    credmon_sync.start()
    stack.push_async_callback(credmon_sync.stop)


async def prime_jwks_cache(settings: Settings, http_client: httpx2.AsyncClient) -> None:
    """Prime the JWKS cache so the first request does not pay the latency cost of a remote fetch."""
    try:
        keys = await get_jwks(settings, http_client)
        logger.info("jwks.cache_primed", key_count=len(keys))
    except Exception as exc:  # noqa: BLE001  # non-fatal prime; broad catch intentional
        # Non-fatal at startup — the cache will be retried on the first request.
        logger.warning("jwks.cache_prime_failed", error=str(exc))
