from __future__ import annotations

# GET /v1/catalog/{service}/tools -- the portal's per-service tool listing
# (the fetch-on-expand companion to GET /v1/catalog). Lives in its own module
# rather than api/permissions.py because it is the one route that opens a
# connection to a backend service, through backend_client.py's list-time
# helpers.
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from af_mcp_broker.api.auth import keycloak_dependency
from af_mcp_broker.authorization import get_principal_permissions
from af_mcp_broker.broker_state import get_broker_state
from af_mcp_broker.principal import Principal
from af_mcp_broker.service_status import ExcludedTool, visible_excluded_tools
from af_mcp_broker.service_tools import (
    ServiceTool,
    ToolListingStatus,
    list_service_tools,
)

router = APIRouter(tags=["permissions"])

# One sentence per service_tools.ToolListingStatus. Sentences are short,
# human, and internals-free -- portal-facing, so unlike permissions.py's
# _STATUS_DETAILS they never name the af_* diagnostic tools. A "{contact}"
# in a sentence is filled with Settings.support_contact.
_STATUS_DETAILS: dict[str, str] = {
    "ok": "Methods listed.",
    "not_linked": "Link your identity to see this service's methods.",
    "expired": "Your linked credential expired. Re-link your identity.",
    "unauthorized": "Your linked credential was rejected. Re-link your identity.",
    "unavailable": "Temporarily unavailable. Try again shortly.",
    # Distinct from "unavailable" (issue #280): a connection-level refusal
    # means the service couldn't even be reached, but this means a request
    # WAS sent and never got a correlated response back in time -- usually a
    # slow/unresponsive backend, though an mcp SDK gap in 1.x (a malformed
    # response never reached the caller) could also produce this exact
    # symptom. The pinned mcp 2.x delivers a JSON-RPC error for a malformed
    # response instead, but the wording still says "may be slow, or may
    # have sent something unexpected" rather than claiming certainty. The
    # broker's own listing deadline (MCP_LIST_TIMEOUT_SECONDS) expiring is
    # reported the same way (issue #589): to the caller it is the same wait.
    "timeout": (
        "This service did not respond in time. It may be slow or "
        "temporarily down, or it may have returned something unexpected — "
        "contact {contact} if this persists."
    ),
    "permission_required": (
        "Your account doesn't have the access this service requires. Contact {contact}."
    ),
}


class ServiceToolsResponse(BaseModel):
    """A service never vanishes from this endpoint for credential reasons.

    ``status``/``status_detail`` say why ``tools`` is empty instead (same
    issue #123 philosophy as GET /v1/catalog's per-server status).
    """

    model_config = ConfigDict(frozen=True)

    name: str
    display_name: str
    description: str
    status: ToolListingStatus
    status_detail: str
    tools: list[ServiceTool]
    # Tools the gateway deliberately turns off for this service, with the
    # operator's reason (issue #575). Config, so listed whatever ``status``
    # says; empty when the caller holds none of the service's permissions.
    excluded_tools: list[ExcludedTool]


@router.get(
    "/catalog/{service}/tools",
    response_model=ServiceToolsResponse,
    summary="List one service's tools as the caller would see them via /mcp",
)
async def get_service_tools(
    service: str,
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
) -> ServiceToolsResponse:
    """Enumerate *service*'s tools as the caller would see them via /mcp.

    Uses the aggregator's own list-time credential logic
    (aggregator.resolve_list_time_credential / fetch_service_tool_listing),
    so what the portal shows always matches what a tools/list through /mcp
    would return for this caller.
    """
    state = get_broker_state(request)
    spec = state.service_registry.get(service)
    if spec is None:
        raise HTTPException(
            status_code=404, detail=f"service '{service}' is not registered"
        )
    listing = await list_service_tools(state, principal, spec)
    return ServiceToolsResponse(
        name=spec.name,
        display_name=spec.display_name or spec.name,
        description=spec.description,
        status=listing.status,
        status_detail=_STATUS_DETAILS[listing.status].format(
            contact=state.settings.support_contact
        ),
        tools=listing.tools,
        excluded_tools=visible_excluded_tools(
            spec,
            get_principal_permissions(principal, state.entitlement_policy),
        ),
    )
