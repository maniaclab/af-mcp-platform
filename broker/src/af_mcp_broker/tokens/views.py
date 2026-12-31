"""PAT response models, returned by ``tokens/service.py`` to the ``/v1/tokens`` and ``/v1/admin/tokens`` routes, and the field constraints every route that takes a PAT's name or note shares."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from af_mcp_broker.client_authorizations import ClientAuthorization
    from af_mcp_broker.token_registry import TokenRecord

# A PAT's name and note as a request carries them: POST /v1/tokens and the
# consent screen's POST /v1/oauth/consent accept the same lengths.
TokenNameField = Annotated[str | None, Field(max_length=200)]
TokenNoteField = Annotated[str | None, Field(max_length=256)]


class MintTokenResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    # Present ONLY in this response — never returned again by GET /v1/tokens.
    token: str
    lookup_id: str
    created_at: str
    # None means the PAT never expires.
    expires_at: str | None
    name: str
    note: str | None
    # None means an identity PAT (this token's authority is always the
    # caller's current permissions); a sorted list of permission names means
    # a permission PAT scoped to at most those (issue #144 step 4) -- see
    # MintTokenRequest.permissions and docs/auth.md's "Permission PATs".
    permission_grant: list[str] | None


class TokenSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    lookup_id: str
    name: str
    note: str | None
    created_at: str
    expires_at: str | None
    # None until revoked; once set, the portal shows a "revoked" status
    # instead of removing the row (see docs/auth.md and issue #115): the row
    # stays until the token sweep deletes it.
    revoked_at: str | None
    last_used_at: str | None
    # See MintTokenResponse.permission_grant -- same meaning, read back from
    # the stored record rather than the mint request.
    permission_grant: list[str] | None
    # The CIMD client_id of the MCP client this PAT was minted for through
    # the OAuth bootstrap; None for a PAT minted on the portal.
    client_id: str | None


class RevokeTokenResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    lookup_id: str
    revoked: bool


class DeleteTokenResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    lookup_id: str
    deleted: bool


class ClearTokensResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    # How many revoked or expired rows were deleted.
    deleted: int


class RevokeAllTokensResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    subject: str
    # lookup_ids this call revoked; tokens that were already revoked or
    # expired are not included.
    revoked: list[str]


class PreviousApproval(BaseModel):
    """The caller's stored approval of a client, which the consent screen pre-fills from."""

    model_config = ConfigDict(frozen=True)

    permissions: list[str]
    expires_in_days: int
    approved_at: str


class ClientAuthorizationSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    client_id: str
    # The client_id URL's host: the client's identity as the consent screen
    # shows it. client_name is only what the client says about itself.
    client_id_host: str
    client_name: str | None
    permissions: list[str]
    expires_in_days: int
    approved_at: str
    # PATs minted for this client that are neither revoked nor expired.
    live_token_count: int


class ClientAuthorizationsResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    authorizations: list[ClientAuthorizationSummary]


class RevokeClientAuthorizationResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    client_id: str
    revoked_token_count: int


def iso(epoch: float) -> str:
    """Render *epoch* as the ISO 8601 UTC timestamp the token responses carry."""
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat()


def to_summary(record: TokenRecord) -> TokenSummary:
    """Return *record* as the listing row the owner and admin listings show."""
    return TokenSummary(
        lookup_id=record.lookup_id,
        name=record.name,
        note=record.note,
        created_at=iso(record.created_at),
        expires_at=iso(record.expires_at) if record.expires_at is not None else None,
        revoked_at=iso(record.revoked_at) if record.revoked_at is not None else None,
        last_used_at=(
            iso(record.last_used_at) if record.last_used_at is not None else None
        ),
        permission_grant=sorted(record.permission_grant)
        if record.permission_grant is not None
        else None,
        client_id=record.client_id,
    )


def client_id_host(client_id: str) -> str:
    """Return the host of a CIMD *client_id* URL ("" when it has none)."""
    return urlparse(client_id).hostname or ""


def to_previous_approval(authorization: ClientAuthorization) -> PreviousApproval:
    """Return *authorization* as the consent screen's ``previous_approval``."""
    return PreviousApproval(
        permissions=sorted(authorization.permissions),
        expires_in_days=authorization.expires_in_days,
        approved_at=iso(authorization.approved_at),
    )


def to_authorization_summary(
    authorization: ClientAuthorization, live_token_count: int
) -> ClientAuthorizationSummary:
    """Return *authorization* as a row of the connected-apps listing."""
    return ClientAuthorizationSummary(
        client_id=authorization.client_id,
        client_id_host=client_id_host(authorization.client_id),
        client_name=authorization.client_name,
        permissions=sorted(authorization.permissions),
        expires_in_days=authorization.expires_in_days,
        approved_at=iso(authorization.approved_at),
        live_token_count=live_token_count,
    )
