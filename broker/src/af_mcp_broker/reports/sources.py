"""The daily report's data, read from the stores every broker replica shares (issue #662).

The report runs in its own pod, so it can read only what the replicas keep
outside their own memory: the Postgres usage store, the feedback inbox, the
notification outbox, the maintenance-mode store, the credmon status record
in Vault, each backend's service-wide listing failure in the shared state
store, and the Keycloak directory for display names. Anything a replica keeps in
memory (an ``in_memory`` backend, or every service's status when no shared
state store is configured) is not visible here; a section built on it says
what setting to change instead of showing a job pod's empty copy.

A service's status is the one ``af_list_mcp_servers`` and ``/v1/catalog``
derive from the same record (issue #719): "available" with no failure on
record, "unavailable" after a failed listing, and "unavailable (timeout)"
after one that did not answer in time. The job never contacts a backend
itself: its pod is not the broker's, so what it could reach says nothing
about what the broker can.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from af_mcp_broker.config import PostgresUsageStoreConfig
from af_mcp_broker.credmon.vault import VaultCredmonSyncState
from af_mcp_broker.feedback.store import PostgresFeedbackStore
from af_mcp_broker.maintenance.store import build_maintenance_store
from af_mcp_broker.principal_directory import KeycloakPrincipalDirectory
from af_mcp_broker.reports.daily import (
    DailyReportSource,
    ErrorSignature,
    ReportSourceUnavailableError,
    ServiceLine,
)
from af_mcp_broker.service_registry import ServiceRegistry, service_list_failure_key
from af_mcp_broker.usage import UsageOutcomeQuery
from af_mcp_broker.usage.postgres import PostgresUsageStore
from af_mcp_broker.user_search import UserSearch
from af_mcp_broker.vault_kv import VaultConnections

if TYPE_CHECKING:
    from collections.abc import Collection
    from datetime import datetime

    import asyncpg
    import httpx2

    from af_mcp_broker.config import Settings
    from af_mcp_broker.credmon.state import CredmonSyncState
    from af_mcp_broker.feedback.models import FeedbackSummary
    from af_mcp_broker.maintenance import MaintenanceModeStore, MaintenanceState
    from af_mcp_broker.notifications.outbox import OutboxCounts, PostgresOutbox
    from af_mcp_broker.service_registry import ServiceSpec
    from af_mcp_broker.shared_state import SharedState
    from af_mcp_broker.usage import UsageCallCount

# What the Services section says when the deployment has no shared state
# store, so each replica keeps its services' status in its own memory.
SERVICES_WITHOUT_SHARED_STATE = (
    "Not available without a shared state store: each broker replica keeps "
    "its services' status in memory. Set SHARED_STATE_URL (chart value "
    "broker.sharedState.url or broker.sharedState.existingSecret)."
)


def _service_status(reason: str | None) -> str:
    """Return the report's status for a service whose recorded listing failure is *reason* (None: none on record)."""
    if reason is None:
        return "available"
    if reason == "unavailable":
        return "unavailable"
    return f"unavailable ({reason})"


class BrokerDailyReportSource(DailyReportSource):
    """Reads the report's data from the broker's shared stores; a store that is None is not readable from here, for the reason in *unavailable*."""

    def __init__(
        self,
        *,
        outbox: PostgresOutbox,
        feedback: PostgresFeedbackStore | None,
        services: list[ServiceSpec],
        shared_state: SharedState | None,
        usage: PostgresUsageStore | None,
        maintenance: MaintenanceModeStore | None,
        user_search: UserSearch | None,
        credmon_state: CredmonSyncState | None,
        unavailable: dict[str, str],
    ) -> None:
        self._outbox = outbox
        self._feedback = feedback
        self._services = services
        self._shared_state = shared_state
        self._usage = usage
        self._maintenance = maintenance
        self._user_search = user_search
        self._credmon_state = credmon_state
        self._unavailable = unavailable

    def _require[T](self, store: T | None, name: str) -> T:
        if store is None:
            raise ReportSourceUnavailableError(self._unavailable[name])
        return store

    async def maintenance(self) -> MaintenanceState:
        return await self._require(self._maintenance, "maintenance").get()

    async def services(self) -> list[ServiceLine]:
        # The store itself, not a FallbackSharedState: a store the job cannot
        # read must fail the section, not show every service as available.
        store = self._require(self._shared_state, "services")
        reasons = await asyncio.gather(
            *(store.get(service_list_failure_key(s.name)) for s in self._services)
        )
        return [
            ServiceLine(
                name=spec.name,
                status=_service_status(reason),
                excluded_tools=len(spec.exclude_tools),
            )
            for spec, reason in zip(self._services, reasons, strict=True)
        ]

    async def usage_calls(self, since: datetime) -> list[UsageCallCount]:
        return await self._require(self._usage, "usage").calls_since(since)

    async def error_signatures(
        self, since: datetime, until: datetime, limit: int
    ) -> list[ErrorSignature]:
        outcomes = await self._require(self._usage, "usage").outcomes(
            UsageOutcomeQuery(since=since, until=until, error_limit=limit)
        )
        # Counts only: the error's text, its fingerprint (which keeps the
        # text's words), the sample audit_id and the callers stay out.
        return [
            ErrorSignature(
                service=e.service,
                method=e.method,
                error_class=e.error_class,
                errors=e.calls,
                users=e.subjects,
                recurring=e.recurring,
            )
            for e in outcomes.top_errors
        ]

    async def active_users_7d(self) -> int:
        activity = await self._require(self._usage, "usage").count_activity(7)
        return activity.active_subjects

    async def display_names(self, subjects: Collection[str]) -> dict[str, str]:
        return await self._require(self._user_search, "users").display_names(subjects)

    async def feedback(self, since: float) -> FeedbackSummary:
        return await self._require(self._feedback, "feedback").summary(since=since)

    async def credmon_status(self) -> dict[str, Any] | None:
        return await self._require(self._credmon_state, "credmon").read_status()

    async def outbox(self, since: float) -> OutboxCounts:
        return await self._outbox.counts_since(since)


async def open_daily_report_source(
    settings: Settings,
    pool: asyncpg.Pool,
    outbox: PostgresOutbox,
    http_client: httpx2.AsyncClient,
    shared_state: SharedState | None,
) -> BrokerDailyReportSource:
    """Open the stores the report reads, on the platform database's *pool* beside the started notification *outbox*; *shared_state* is the replicas' shared state store, None when the deployment has none."""
    unavailable: dict[str, str] = {}
    if shared_state is None:
        unavailable["services"] = SERVICES_WITHOUT_SHARED_STATE
    registry = ServiceRegistry(settings.builtin_service_name)
    registry.load(settings.services_file)
    builtin = registry.builtin_service()
    vaults = VaultConnections(http_client)

    usage = None
    usage_store = settings.usage_store
    if isinstance(usage_store, PostgresUsageStoreConfig):
        # retention_days=0: the replicas run the rollup, not the report.
        usage = PostgresUsageStore(pool)
        await usage.start()
    else:
        unavailable["usage"] = (
            "Not available with the in-memory usage store: set USAGE_STORE_BACKEND "
            "(chart value broker.usage.backend) to postgres."
        )

    feedback = None
    if settings.feedback_enabled:
        feedback = PostgresFeedbackStore(pool)
        await feedback.start()
    else:
        unavailable["feedback"] = "Not available while FEEDBACK_ENABLED is false."

    maintenance = None
    if settings.maintenance_mode_backend == "in_memory":
        unavailable["maintenance"] = (
            "Not available with the in-memory maintenance-mode store: set "
            "MAINTENANCE_MODE_BACKEND (chart value broker.maintenanceMode.backend) "
            "to postgres or vault."
        )
    else:
        maintenance = build_maintenance_store(settings, vaults, pool)
        await maintenance.start()

    user_search = None
    secret = settings.keycloak_admin_client_secret.get_secret_value()
    if settings.keycloak_admin_client_id and secret:
        user_search = UserSearch(
            KeycloakPrincipalDirectory(
                settings, settings.keycloak_admin_client_id, secret, http_client
            )
        )
    else:
        unavailable["users"] = (
            "Not available without the Keycloak admin service account: set "
            "KEYCLOAK_ADMIN_CLIENT_ID and KEYCLOAK_ADMIN_CLIENT_SECRET."
        )

    credmon_state = None
    api = settings.credmon_api
    if api is not None:
        credmon_state = VaultCredmonSyncState(
            vaults.connect(api.vault),
            kv_path_prefix=settings.vault_kv_paths.credmon_state,
        )
    else:
        unavailable["credmon"] = "Not available while CREDMON_ENABLED is false."

    return BrokerDailyReportSource(
        outbox=outbox,
        feedback=feedback,
        services=[s for s in registry.all_services() if s.name != builtin.name],
        shared_state=shared_state,
        usage=usage,
        maintenance=maintenance,
        user_search=user_search,
        credmon_state=credmon_state,
        unavailable=unavailable,
    )
