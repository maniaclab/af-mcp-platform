from __future__ import annotations

from typing import TYPE_CHECKING, Literal

import structlog
from pydantic import BaseModel, ConfigDict

from af_mcp_broker.authorization import (
    ActionType,
    get_action_type,
    get_principal_permissions,
    groups_granting_any,
)
from af_mcp_broker.constants import BUILTIN_SERVICE_NAME
from af_mcp_broker.logging import current_request_id
from af_mcp_broker.service_registry import (
    LIST_IDENTITIES_TOOL_NAME,
    SERVICE_WIDE_LIST_FAILURES,
    WHOAMI_TOOL_NAME,
    namespaced_tool_name,
)

if TYPE_CHECKING:
    from af_mcp_broker.authorization import EntitlementPolicy
    from af_mcp_broker.credentials import CredentialRegistry
    from af_mcp_broker.principal import Principal
    from af_mcp_broker.service_registry import ServiceRegistry, ServiceSpec

logger = structlog.get_logger(__name__)

# Per-service availability status for /v1/catalog (issue #123). A short,
# canned sentence per status -- never an upstream error body or policy/group
# detail (see service_status below). A "{contact}" in a sentence is filled
# with Settings.support_contact.
ServiceStatus = Literal[
    "available",
    "link_required",
    "permission_required",
    "unavailable",
    "misconfigured",
]

# Why a "link_required" service needs a link: the caller never linked the
# identity ("not_linked"), linked it and the backend rejected the stored
# credential ("rejected"), linked it and the credential ran out with nothing
# to renew it ("expired", see CredentialProvider.is_expired), or
# authenticated with a PAT, which cannot check
# or use a link that needs an interactive sign-in session
# ("session_required", see CredentialProvider.requires_interactive_session).
# None for every other status.
LinkState = Literal["not_linked", "rejected", "expired", "session_required"]

STATUS_DETAILS: dict[ServiceStatus, str] = {
    "available": "Available.",
    "link_required": (
        "Link your identity to use this service. Call the "
        f"{BUILTIN_SERVICE_NAME} service's `{LIST_IDENTITIES_TOOL_NAME}` "
        "method to see which identity provider it needs."
    ),
    "permission_required": (
        "Your account doesn't have the access this service requires. "
        "Contact {contact}. "
        f"Call the {BUILTIN_SERVICE_NAME} service's "
        f"`{WHOAMI_TOOL_NAME}` method to see your current permissions."
    ),
    "unavailable": "Temporarily unavailable. Try again shortly.",
    "misconfigured": "This service is misconfigured. Contact {contact}.",
}

# A stored credential that was itself rejected (a recorded "unauthorized"
# listing failure -- see aggregator.py's _classify_list_failure) still maps
# to "link_required" (re-linking is the fix, same as never having linked at
# all), but the sentence should say "re-link", not "link for the first time".
RELINK_DETAIL = (
    "Your linked credential was rejected. Re-link your identity. Call the "
    f"{BUILTIN_SERVICE_NAME} service's `{LIST_IDENTITIES_TOOL_NAME}` method "
    "to see which identity provider to re-link."
)

# A caller whose linked credential ran out with nothing to renew it
# (link_state "expired"): re-linking is the fix, the same as "rejected", but
# nothing was wrong with the credential.
EXPIRED_DETAIL = (
    "Your linked credential expired. Re-link your identity. Call the "
    f"{BUILTIN_SERVICE_NAME} service's `{LIST_IDENTITIES_TOOL_NAME}` method "
    "to see which identity provider to re-link."
)

# A PAT caller of a service (or identity provider) whose credential needs an
# interactive Keycloak sign-in: the broker cannot check the link with a PAT,
# so it says that instead of "not linked" (issue #601). Shared by
# af_list_identities, af_link_identity and the catalog.
SESSION_REQUIRED_LINK_DETAIL = (
    "Cannot check this link with a personal access token: it needs an "
    "interactive Keycloak sign-in, which calls made with a personal access "
    "token cannot use. Check the link on the portal's Identities page."
)

# "misconfigured" for a service whose backend advertises tools but none the
# broker can route (see service_status) -- distinct from the generic
# sentence so the catalog says why the service shows no tools.
NO_ROUTABLE_TOOLS_DETAIL = (
    "No routable tools: the service advertises tools the gateway cannot "
    "route ({advertised} advertised, 0 routable). Contact {contact}."
)


class PermissionGrant(BaseModel):
    """One permission a principal holds, with the service targets that require it; the shape of ``GET /v1/permissions``'s grants and the consent screen's ``available_permissions``."""

    model_config = ConfigDict(frozen=True)

    permission: str
    targets: list[str]
    action_types: list[ActionType]


def permission_grants(
    principal: Principal, policy: EntitlementPolicy, registry: ServiceRegistry
) -> list[PermissionGrant]:
    """Build per-permission grants from the principal's permissions.

    For each granted permission we list the targets that require it, per the
    service registry's ``required_permission`` (services.yaml is the sole
    source of truth for that mapping -- see issue #60). A dict-form
    required_permission can require different permissions for different
    tools, so a service can legitimately appear as a target under more than
    one grant (see ``ServiceSpec.all_required_permissions``). The action
    type is the permission's own (no target, so no target_action_types
    override applies).
    """
    caps = get_principal_permissions(principal, policy)
    grants: list[PermissionGrant] = []
    for cap in sorted(caps):
        targets = sorted(
            spec.name
            for spec in registry.all_services()
            if cap in spec.all_required_permissions()
        )
        grants.append(
            PermissionGrant(
                permission=cap,
                targets=targets,
                action_types=[get_action_type("", "", cap, policy)],
            )
        )
    return grants


class ExcludedTool(BaseModel):
    """One tool a service's ``exclude_tools`` turns off on this gateway, and why (issue #575)."""

    model_config = ConfigDict(frozen=True)

    # The wire (namespaced) name a caller would call it by.
    name: str
    # Operator-written plain text: why it is off, and what to use instead.
    reason: str


def visible_excluded_tools(spec: ServiceSpec, caps: set[str]) -> list[ExcludedTool]:
    """Return *spec*'s excluded tools, by wire name, to a caller holding *caps* who could see any of its tools; empty otherwise.

    The gate is ServiceSpec.holds_any_required_permission, the same "is at
    least one tool possibly reachable" check the catalog applies, so an
    exclusion never names a tool of a service the caller cannot use. af_list_mcp_servers,
    af_search_tools, a tools/call of an excluded name, and
    GET /v1/catalog/{service}/tools all read this.
    """
    if not spec.holds_any_required_permission(caps):
        return []
    return sorted(
        (
            ExcludedTool(name=namespaced_tool_name(spec, native), reason=reason)
            for native, reason in spec.exclude_tools.items()
        ),
        key=lambda tool: tool.name,
    )


def granting_groups_for(
    spec: ServiceSpec, status: ServiceStatus, policy: EntitlementPolicy
) -> list[str]:
    """Return the groups granting a permission *spec* requires: empty unless *status* is "permission_required"."""
    if status != "permission_required":
        return []
    return groups_granting_any(policy, spec.all_required_permissions())


async def service_status(
    spec: ServiceSpec,
    principal: Principal,
    caps: set[str],
    credential_registry: CredentialRegistry,
    registry: ServiceRegistry,
    *,
    support_contact: str,
) -> tuple[ServiceStatus, str, str | None, LinkState | None]:
    """Derive one service's per-caller availability status for /v1/catalog (issue #123) from data the broker already has -- never an upstream probe of the service itself, an upstream error body, or a policy internal (see STATUS_DETAILS's canned sentences). The groups that would grant a missing permission travel separately, as CatalogServer.granting_groups.

    Precedence mirrors the real enforcement order (AuthorizationMiddleware
    checks entitlement before a client_factory ever attempts to mint a
    credential -- see aggregator.py's _bearer_factory): a missing permission
    is reported before a credential problem, since the credential is moot
    until the permission gate is fixed. Returns
    ``(status, status_detail, request_id, link_state)`` --
    request_id is set only for the two admin-actionable statuses and
    link_state only for "link_required".

    For a dict-form required_permission a service can require several
    different permissions across its tools -- "available" here means the
    caller holds at least one of them (some tool is callable), matching
    EntitlementMiddleware's per-tool tools/list filtering rather than an
    all-or-nothing gate on a single value.
    """
    if not spec.holds_any_required_permission(caps):
        request_id = current_request_id()
        logger.info(
            "catalog.service_status_flagged",
            subject=principal.subject,
            target=spec.name,
            status="permission_required",
            request_id=request_id,
        )
        return (
            "permission_required",
            STATUS_DETAILS["permission_required"].format(contact=support_contact),
            request_id,
            None,
        )

    # A backend whose every advertised tool lost the service's prefix (a
    # rename under apply_namespace: false -- ToolRouting, recorded by
    # aggregator.py's _ObservableProxyProvider) leaves callers with zero
    # tools however linked they are: a platform misconfiguration, checked
    # before the credential like the missing-provider case below.
    routing = registry.tool_routing(spec.name)
    if routing is not None and routing.advertised > 0 and routing.routable == 0:
        request_id = current_request_id()
        logger.info(
            "catalog.service_status_flagged",
            subject=principal.subject,
            target=spec.name,
            status="misconfigured",
            request_id=request_id,
        )
        return (
            "misconfigured",
            NO_ROUTABLE_TOOLS_DETAIL.format(
                advertised=routing.advertised, contact=support_contact
            ),
            request_id,
            None,
        )

    if spec.auth_type == "none":
        # No permission gate (or one just satisfied) and no user credential
        # needed at all -- nothing left to block on except a backend that is
        # down. Only the service-wide "unavailable" or "timeout" record
        # applies: the caller-specific reasons are about a per-user
        # credential this service has none of.
        if (
            await registry.recent_list_failure(spec.name, principal.subject)
            in SERVICE_WIDE_LIST_FAILURES
        ):
            return "unavailable", STATUS_DETAILS["unavailable"], None, None
        return "available", STATUS_DETAILS["available"], None, None

    try:
        provider = await credential_registry.resolve(spec.name)
    except KeyError:
        # auth_type is "bearer"/"x509" (a credential IS expected) but no
        # provider resolves for this target -- a platform misconfiguration,
        # not something the caller can fix themselves.
        request_id = current_request_id()
        logger.info(
            "catalog.service_status_flagged",
            subject=principal.subject,
            target=spec.name,
            status="misconfigured",
            request_id=request_id,
        )
        return (
            "misconfigured",
            STATUS_DETAILS["misconfigured"].format(contact=support_contact),
            request_id,
            None,
        )

    if provider.requires_interactive_session(principal):
        return (
            "link_required",
            SESSION_REQUIRED_LINK_DETAIL,
            None,
            "session_required",
        )
    if not await provider.is_linked(principal):
        if await provider.is_rejected(principal):
            return "link_required", RELINK_DETAIL, None, "rejected"
        if await provider.is_expired(principal):
            return "link_required", EXPIRED_DETAIL, None, "expired"
        return "link_required", STATUS_DETAILS["link_required"], None, "not_linked"

    # Permission satisfied, provider resolves, and linked -- the live checks
    # above all say "available". Factor in a recent classified tools/list
    # failure (ServiceRegistry.record_list_failure, written by aggregator.py's
    # _ObservableProxyProvider) as a best-effort refinement, without an extra
    # live probe of the service itself. "not_linked" can't appear here (the
    # live is_linked() check above already accounts for it); "unauthorized"
    # means the stored credential itself was rejected, so re-linking (not
    # waiting it out) is the fix. A provider that tracks rejection itself
    # already answered above through is_rejected(): its credential may have
    # been refreshed or re-linked since the 401 behind the record, so the
    # record doesn't count for it. A "timeout" record shows as "unavailable":
    # the catalog has one status for a backend that did not answer.
    failure = await registry.recent_list_failure(spec.name, principal.subject)
    if failure in SERVICE_WIDE_LIST_FAILURES:
        return "unavailable", STATUS_DETAILS["unavailable"], None, None
    if failure == "unauthorized" and not provider.tracks_rejection:
        return "link_required", RELINK_DETAIL, None, "rejected"

    return "available", STATUS_DETAILS["available"], None, None
