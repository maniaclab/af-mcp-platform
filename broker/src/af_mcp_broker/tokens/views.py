"""PAT response models, returned by ``tokens/service.py`` to the ``/v1/tokens`` and ``/v1/admin/tokens`` routes."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from af_mcp_broker.token_registry import TokenRecord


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
    )
