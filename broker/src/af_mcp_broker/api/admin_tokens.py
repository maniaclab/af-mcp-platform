"""GET/DELETE /v1/admin/tokens -- admin listing and revocation of another principal's PATs (issue #336), and of the MCP clients they approved.

Gated by ``require_admin_route``: ``platform:users:read`` to list,
``platform:tokens:revoke`` to revoke. Without these, cutting off one user during an
incident meant hand-editing Vault; here an admin lists a principal's PATs,
revokes one, or revokes all of a principal's active PATs in one CAS write.

Revocation is the same ``TokenRegistry.revoke``/``revoke_all`` an owner's own
``DELETE /v1/tokens/{lookup_id}`` uses: it sets ``revoked_at`` on the record,
which PAT validation checks on every request, so it takes effect on the
owner's next request. Each revoked token emits a ``token.revoked`` audit
event with the admin as ``subject`` (the actor) and the owner in
``args_summary`` as ``subject=`` -- the same event name the owner-initiated
route emits, so one query finds every revocation.

``/v1/admin/oauth/authorizations`` does the same for a principal's approved
MCP clients, under the same two permissions: listing them, or revoking one
together with every PAT minted for it.

Deliberately no admin delete-of-row: clearing revoked rows is the owner's
housekeeping (``DELETE /v1/tokens/{lookup_id}/record``); an admin has no need
to erase the tombstone of a token they revoked.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request

from af_mcp_broker.api.auth import require_admin_route
from af_mcp_broker.broker_state import get_broker_state
from af_mcp_broker.principal import Principal
from af_mcp_broker.tokens.views import (
    ClientAuthorizationsResponse,
    RevokeAllTokensResponse,
    RevokeClientAuthorizationResponse,
    RevokeTokenResponse,
    TokenSummary,
)

router = APIRouter(prefix="/admin/tokens", tags=["admin"])
authorizations_router = APIRouter(prefix="/admin/oauth/authorizations", tags=["admin"])


@router.get(
    "",
    response_model=list[TokenSummary],
    summary="List another principal's PATs (admin)",
)
async def list_principal_tokens(
    request: Request,
    admin: Annotated[Principal, Depends(require_admin_route)],
    subject: Annotated[str, Query(min_length=1)],
) -> list[TokenSummary]:
    return await get_broker_state(request).tokens.list_tokens_of(admin, subject)


@router.delete(
    "/{lookup_id}",
    response_model=RevokeTokenResponse,
    summary="Revoke one PAT of any principal (admin)",
)
async def revoke_principal_token(
    lookup_id: str,
    request: Request,
    admin: Annotated[Principal, Depends(require_admin_route)],
) -> RevokeTokenResponse:
    return await get_broker_state(request).tokens.revoke_token_of_anyone(
        admin, lookup_id
    )


@router.delete(
    "",
    response_model=RevokeAllTokensResponse,
    summary="Revoke every active PAT of a principal (admin)",
)
async def revoke_all_principal_tokens(
    request: Request,
    admin: Annotated[Principal, Depends(require_admin_route)],
    subject: Annotated[str, Query(min_length=1)],
) -> RevokeAllTokensResponse:
    return await get_broker_state(request).tokens.revoke_all_tokens_of(admin, subject)


@authorizations_router.get(
    "",
    response_model=ClientAuthorizationsResponse,
    summary="List another principal's approved MCP clients (admin)",
)
async def list_principal_authorizations(
    request: Request,
    admin: Annotated[Principal, Depends(require_admin_route)],
    subject: Annotated[str, Query(min_length=1)],
) -> ClientAuthorizationsResponse:
    return await get_broker_state(request).tokens.list_client_authorizations_of(
        admin, subject
    )


@authorizations_router.delete(
    "/{client_id:path}",
    response_model=RevokeClientAuthorizationResponse,
    summary="Revoke a principal's approved MCP client and its PATs (admin)",
)
async def revoke_principal_authorization(
    request: Request,
    admin: Annotated[Principal, Depends(require_admin_route)],
    client_id: Annotated[str, Path()],
    subject: Annotated[str, Query(min_length=1)],
) -> RevokeClientAuthorizationResponse:
    return await get_broker_state(request).tokens.revoke_client_authorization_of(
        admin, subject, client_id
    )
