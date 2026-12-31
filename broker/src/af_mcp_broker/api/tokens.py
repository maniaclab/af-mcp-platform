"""Broker-issued identity PAT bootstrap — POST/GET/DELETE /v1/tokens (issue #144 step 2a).

Not an RFC 8693 token exchange (the design of issues #24/#115/#116 and
PR #28): instead of exchanging the caller's Keycloak JWT for another JWT via
Standard Token Exchange, ``POST /v1/tokens`` mints a broker-issued PAT
directly (``pat.mint_pat`` -- 256-bit random secret, SHA-256 hashed for
storage, plaintext returned exactly once). No Keycloak round trip is needed
to mint one, so there is no "minting not configured" (503) or "Keycloak
rejected the exchange" (502) failure mode -- mint either succeeds for any authenticated principal or fails on something this
endpoint itself controls (rate limit, duplicate name, validation).

**This endpoint's own authentication is a Keycloak JWT** via
``keycloak_dependency``; only what it *returns* is a PAT.
This is deliberate and security-load-bearing, not an oversight: ``/v1`` stays
Keycloak-JWT-only precisely so a PAT can never authenticate here. If a PAT
could mint further PATs, a single leaked credential would become
self-renewing, and revocation would degrade into whack-a-mole against
tokens the leaked one itself created (GitHub disallows this by default for
the same reason). A PAT is therefore always traceable back to an
interactive Keycloak login -- whether initiated from the portal (this
endpoint) or the OAuth discovery bootstrap flow (``api/mcp_oauth.py``,
issue #140), whose consent step the user approves in the portal with
their Keycloak JWT. See
``pat_auth.py``'s module
docstring for where PATs *are* accepted (``/mcp``, via
``mcp/middleware/identity_mw.py``'s ``AsgiAuthMiddleware``).

Storage is the **PAT store** (``token_registry.py``, adapted from the
original manual-bearer registry): identity and metadata only -- no groups,
no permissions, no authorization data (see that module's docstring). This
endpoint never resolves or stores the caller's groups; the resulting PAT's
authority is always re-resolved fresh at validation time from
``principal_cache.py``, keyed by ``principal_id`` (the caller's Keycloak
``sub``).

Design notes / known limitations (see the PR description for the full
writeup — these are real gaps, not oversights):

* Listing covers every PAT minted for the principal regardless of mint
  path -- both this endpoint and the OAuth discovery bootstrap flow
  (``api/mcp_oauth.py``, through ``TokenService.mint_for_client``) mint
  through the same ``TokenRegistry.put()`` primitives, keyed by the same
  ``principal_id``,
  and ``TokenRegistryBackend.list_for_principal()`` has no mint-source
  filter.
* ``name`` is a unique-per-principal identifier, not free text (issue #116,
  carried forward): minting a second token whose name matches an existing
  *live* one for the same principal (case-insensitive) is rejected with 409.
  "Live" excludes revoked and expired tokens -- a name freed up by
  revocation or natural expiry can be reused, since the dead token cannot
  be mistaken for the new one. The uniqueness enforcement lives in
  ``token_registry.TokenRegistryBackend.add()`` (see that module's
  docstring), not here, so it stays correct under concurrent mints from
  multiple broker replicas.
* ``note`` is an optional, free-text, user-supplied field -- purely
  self-descriptive, never consumed by the broker, stored alongside the
  record and shown back on mint/list. Absent (``None``) unless supplied.
* Expiry default is 90 days (``Settings.pat_default_expiry_days``);
  never-expiring is an explicit opt-in (``MintTokenRequest.never_expires``),
  logged loudly when used, never the default.
* ``permissions`` (issue #144 step 4) mints a **permission PAT** -- see
  ``MintTokenRequest.permissions``'s docstring and docs/auth.md's
  "Permission PATs" section for the mint-time-validation-vs-enforcement
  split. Absent (``None``, the default) mints an ordinary identity PAT,
  unchanged from every PAT minted before this field existed.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from af_mcp_broker.api.auth import keycloak_dependency
from af_mcp_broker.broker_state import get_broker_state
from af_mcp_broker.principal import Principal
from af_mcp_broker.tokens.views import (
    ClearTokensResponse,
    DeleteTokenResponse,
    MintTokenResponse,
    RevokeTokenResponse,
    TokenSummary,
)

router = APIRouter(prefix="/tokens", tags=["tokens"])

_MAX_NAME_LENGTH = 200
_MAX_NOTE_LENGTH = 256
_MIN_EXPIRES_IN_DAYS = 1
_MAX_EXPIRES_IN_DAYS = 3650

# ---------------------------------------------------------------------------
# Request model
# ---------------------------------------------------------------------------


class MintTokenRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    # Optional; a server-generated default (see default_token_name) is used
    # when absent so every record always has a displayable name. Unique per
    # principal among live (non-revoked, unexpired-or-never-expiring) tokens,
    # case-insensitively -- see this module's docstring and token_registry.py.
    name: str | None = Field(default=None, max_length=_MAX_NAME_LENGTH)
    # Optional free-text note (issue #116) -- purely self-descriptive, never
    # consumed by the broker. None (absent) by default.
    note: str | None = Field(default=None, max_length=_MAX_NOTE_LENGTH)
    # None (the default) means "use Settings.pat_default_expiry_days" --
    # resolved in TokenService.mint, not here, so the default tracks the broker's
    # configured value rather than a value frozen into this model.
    expires_in_days: int | None = Field(
        default=None, ge=_MIN_EXPIRES_IN_DAYS, le=_MAX_EXPIRES_IN_DAYS
    )
    # Explicit opt-in for a PAT that never expires (issue #144's design
    # notes) -- never the default. Mutually exclusive with expires_in_days;
    # see _validate_expiry below.
    never_expires: bool = False
    # Optional explicit permission grant (issue #144 step 4). None (the
    # default) mints an ordinary identity PAT: its authority is always the
    # caller's CURRENT permissions, re-derived fresh on every request, same
    # as before this field existed. A non-None value mints a **permission
    # PAT** instead: TokenService.mint validates it's a subset of the
    # caller's permissions at mint time, purely for a clear error message
    # naming any offending permission -- that check is advisory only, never
    # the thing standing between a caller and extra access. Enforcement is
    # the intersection ``authorization.get_principal_permissions`` performs
    # against the caller's current permissions on every request, and does
    # not depend on this validation having run; see docs/auth.md's
    # "Permission PATs" section.
    permissions: list[str] | None = None

    @model_validator(mode="after")
    def _validate_expiry(self) -> MintTokenRequest:
        if self.never_expires and self.expires_in_days is not None:
            raise ValueError("Set either never_expires or expires_in_days, not both.")
        return self


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.post(
    "",
    response_model=MintTokenResponse,
    summary="Mint a new identity PAT for programmatic-client bootstrap",
)
async def mint_token(
    body: MintTokenRequest,
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
) -> MintTokenResponse:
    """Mint a broker-issued PAT for the calling (Keycloak-JWT-authenticated) principal.

    Authentication for THIS route is unchanged (``keycloak_dependency`` --
    the same JWT dependency every other ``/v1`` route uses). Only the
    returned credential type changed, from an RFC 8693 token-exchange JWT to
    a PAT -- see this module's docstring for why a PAT must never be able to
    authenticate here.
    """
    # The rate limit, the grant check, a duplicate name and the audit record
    # are the service's; the app maps its TokenError subclasses onto the
    # same 429/400/409 responses.
    return await get_broker_state(request).tokens.mint(
        principal,
        name=body.name,
        note=body.note,
        expires_in_days=body.expires_in_days,
        never_expires=body.never_expires,
        permissions=body.permissions,
    )


@router.get(
    "",
    response_model=list[TokenSummary],
    summary="List PATs issued to the caller",
)
async def list_tokens(
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
) -> list[TokenSummary]:
    """List PATs the caller owns.

    Covers every PAT minted for the caller regardless of mint path --
    both ``POST /v1/tokens`` and the OAuth discovery bootstrap flow mint
    through the same ``TokenRegistry``, keyed by the same principal id (see
    this module's docstring). Revoked rows stay listed (``revoked_at`` set)
    rather than disappearing, so the portal can show a revoked/active/expired
    status.
    """
    return await get_broker_state(request).tokens.list_own(principal)


@router.delete(
    "/{lookup_id}",
    response_model=RevokeTokenResponse,
    summary="Revoke a PAT before its natural expiry",
)
async def revoke_token(
    lookup_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
) -> RevokeTokenResponse:
    return await get_broker_state(request).tokens.revoke_own(principal, lookup_id)


@router.delete(
    "/{lookup_id}/record",
    response_model=DeleteTokenResponse,
    summary="Delete the row of a revoked or expired PAT",
)
async def delete_token_record(
    lookup_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
) -> DeleteTokenResponse:
    """Hard-delete the caller's own token row, so revoked and expired rows do not pile up on the Tokens page.

    Distinct from ``DELETE /v1/tokens/{lookup_id}``, which revokes and keeps
    the row as a tombstone. An active token is refused with 409: revoke it
    first, so a single mis-click can never both disable and erase a
    credential.
    """
    return await get_broker_state(request).tokens.delete_own_record(
        principal, lookup_id
    )


@router.delete(
    "",
    response_model=ClearTokensResponse,
    summary="Delete every revoked or expired PAT row the caller owns",
)
async def clear_inactive_tokens(
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
    inactive: Annotated[bool, Query()],
) -> ClearTokensResponse:
    """Delete the caller's revoked and expired token rows; active tokens are never touched.

    ``inactive=true`` is required: a bare ``DELETE /v1/tokens`` (or
    ``inactive=false``) is rejected with 422 rather than doing anything.
    """
    if not inactive:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="inactive=true is required",
        )
    return await get_broker_state(request).tokens.clear_own_inactive(principal)
