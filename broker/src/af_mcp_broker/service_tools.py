"""One service's tools as a caller would see them through ``/mcp``.

Shared by ``GET /v1/catalog/{service}/tools`` (``api/catalog_tools.py``),
which turns the listing into the portal's response, and
``GET /v1/rate-limits`` (``api/rate_limits.py``), which matches the
caller's tools against each rule. It opens a connection to a backend
service, through ``backend_client.py``'s list-time helpers.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import structlog

# Runtime import (not TYPE_CHECKING): pydantic must resolve
# ServiceTool.annotations' annotation when the model class is built.
from mcp.types import ToolAnnotations  # noqa: TC002
from pydantic import BaseModel, ConfigDict

from af_mcp_broker.authorization import (
    DISABLED_PERMISSION,
    ActionType,
    get_action_type,
    get_principal_permissions,
)
from af_mcp_broker.backend_client import (
    ToolListingEntry,
    fetch_service_tool_listing,
    resolve_list_time_credential,
)
from af_mcp_broker.backend_errors import NotLinkedForListingError

if TYPE_CHECKING:
    from af_mcp_broker.authorization import EntitlementPolicy
    from af_mcp_broker.broker_state import BrokerState
    from af_mcp_broker.principal import Principal
    from af_mcp_broker.service_registry import ServiceRegistry, ServiceSpec

logger = structlog.get_logger(__name__)

# The status vocabulary matches backend_client.py's classify_failure one-to-one
# (plus "ok", the locally-derived "permission_required", and "expired" from
# NotLinkedForListingError), so a portal
# status and an `aggregator.service_list_failed` log line for the same
# service always speak the same language.
ToolListingStatus = Literal[
    "ok",
    "not_linked",
    "expired",
    "unauthorized",
    "unavailable",
    "timeout",
    "permission_required",
]


class ServiceTool(BaseModel):
    """One tool as a caller sees it through /mcp.

    Carries the (namespace-applied) name, the description, the same
    read/state_change action type real enforcement resolves, and the exact
    permission this tool requires (a dict-form required_permission can vary
    per tool -- see ServiceRegistry.required_permission_for) -- never the
    full input schema (the payload stays light; schemas belong to the MCP
    client, not the catalog). ``annotations`` and ``has_output_schema``
    (issue #238 B.7) are the same metadata a real ``tools/list`` through
    /mcp carries, forwarded here so the portal can show a read/write badge
    (annotations.read_only_hint) once a backend declares one; ``policy.yaml``
    stays authoritative for actual enforcement (``action_type``/
    ``permission`` above) -- annotations are visibility only.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    description: str
    action_type: ActionType
    # "__none__" covers both the explicit opt-in and an omitted (credential-
    # layer-only) required_permission -- same convention as
    # CatalogServer.permission (api/permissions.py). Always a concrete value
    # here: a tool this caller can't hold a satisfying permission for
    # (denied, or DISABLED_PERMISSION) is never included in the response at
    # all -- see _listing's filtering.
    permission: str
    annotations: ToolAnnotations | None
    has_output_schema: bool


@dataclass(frozen=True)
class ServiceToolListing:
    """Why *tools* is what it is: ``status`` says why it is empty, when it is."""

    status: ToolListingStatus
    tools: list[ServiceTool]


def _listing(
    spec: ServiceSpec,
    status: ToolListingStatus,
    tools: list[ToolListingEntry],
    policy: EntitlementPolicy,
    registry: ServiceRegistry,
    caps: set[str],
) -> ServiceToolListing:
    """Build the listing, filtering *tools* to the ones *caps* actually satisfies.

    A dict-form required_permission can gate different tools of
    the same service differently (or disable one outright), so this mirrors
    EntitlementMiddleware's per-tool tools/list filtering rather than the
    single all-or-nothing gate list_service_tools applies before ever
    fetching *tools*.
    """
    visible: list[ServiceTool] = []
    for entry in tools:
        permission = registry.required_permission_for(entry.name, spec)
        if permission == DISABLED_PERMISSION:
            continue
        if (
            permission is not None
            and permission != "__none__"
            and permission not in caps
        ):
            continue  # a real permission this caller doesn't hold
        action_type = get_action_type(
            spec.name,
            entry.name,
            permission,
            policy,
            declared=spec.tool_action_types.get(entry.name),
        )
        visible.append(
            ServiceTool(
                name=entry.name,
                description=entry.description,
                action_type=action_type,
                permission=permission if permission is not None else "__none__",
                annotations=entry.annotations,
                has_output_schema=entry.has_output_schema,
            )
        )
    return ServiceToolListing(status=status, tools=visible)


async def list_service_tools(
    state: BrokerState, principal: Principal, spec: ServiceSpec
) -> ServiceToolListing:
    """Enumerate *spec*'s tools as *principal* would see them via /mcp, with the listing status when they cannot be listed."""
    registry = state.service_registry
    policy = state.entitlement_policy
    caps = get_principal_permissions(principal, policy)

    # Same pre-fetch gate /v1/catalog's status derivation applies (issue #60,
    # per-tool-aware): if the caller holds none of the permissions this
    # service could possibly require, no tool of it could be visible either
    # -- skip the fetch entirely rather than probing the service (or the
    # cache) just to filter everything back out.
    if not spec.holds_any_required_permission(caps):
        return _listing(spec, "permission_required", [], policy, registry, caps)

    if spec.builtin:
        # The builtin gateway service's methods (issue #240) are the
        # aggregator's own local tools (mcp/diagnostics.py) -- there is no
        # backend to HTTP-fetch and no credential to resolve, so list them
        # straight from the mounted FastMCP instance's local provider.
        local_tools = await state.mcp_aggregator.local_provider.list_tools()
        tools = sorted(
            (
                ToolListingEntry(
                    name=tool.name,
                    description=tool.description or "",
                    annotations=tool.annotations,
                    has_output_schema=tool.output_schema is not None,
                )
                for tool in local_tools
            ),
            key=lambda entry: entry.name,
        )
        return _listing(spec, "ok", tools, policy, registry, caps)

    # One deadline over the whole live attempt (credential resolution and the
    # backend round trip), the same Settings.mcp_list_timeout_seconds that
    # bounds a tools/list through /mcp, so a hung backend or credential store
    # cannot hold this request past the portal's own timeout.
    settings = state.settings
    deadline = asyncio.timeout(settings.mcp_list_timeout_seconds)
    try:
        async with deadline:
            credential_registry = state.credential_registry
            broker_token_issuer = state.broker_token_issuer
            try:
                credential = await resolve_list_time_credential(
                    spec, credential_registry, principal, broker_token_issuer
                )
            except NotLinkedForListingError as exc:
                # A rejected credential reads as "unauthorized" (re-link), matching
                # the catalog's "rejected" link state, not "not_linked"; one that
                # ran out reads as "expired", the catalog's own word for it.
                status: ToolListingStatus = "not_linked"
                if exc.rejected:
                    status = "unauthorized"
                elif exc.expired:
                    status = "expired"
                logger.info(
                    "catalog.tools_list_skipped",
                    subject=principal.subject,
                    target=spec.name,
                    status=status,
                )
                return _listing(spec, status, [], policy, registry, caps)
            skip_reason = credential.skip_reason

            # The cache only ever short-circuits a caller whose credential
            # resolution succeeded (skip_reason None) -- a degraded caller
            # (not linked, provider unavailable) always goes to the live attempt so
            # their status reflects *their* credential state, never another
            # caller's cached success.
            cache = state.tool_listing_cache
            if skip_reason is None:
                cached = cache.get(spec.name, spec.tools_cache_ttl)
                if cached is not None:
                    return _listing(spec, "ok", cached, policy, registry, caps)

            status, tools = await fetch_service_tool_listing(spec, credential)
            if status == "ok":
                if skip_reason is None:
                    cache.put(spec.name, tools)
            elif status in ("unavailable", "timeout"):
                logger.warning(
                    "catalog.tools_list_failed",
                    subject=principal.subject,
                    target=spec.name,
                    status=status,
                )
            else:
                # not_linked / unauthorized: the caller's own credential
                # state, an expected outcome rather than a failure.
                logger.info(
                    "catalog.tools_list_skipped",
                    subject=principal.subject,
                    target=spec.name,
                    status=status,
                )
            return _listing(spec, status, tools, policy, registry, caps)
    except TimeoutError:
        if not deadline.expired():
            raise
        logger.warning(
            "catalog.tools_list_failed",
            subject=principal.subject,
            target=spec.name,
            status="timeout",
            reason="list_deadline_exceeded",
        )
        return _listing(spec, "timeout", [], policy, registry, caps)
