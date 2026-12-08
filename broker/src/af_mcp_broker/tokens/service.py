"""The PAT feature's one service layer (issue #609), shared by every caller of the token registry.

The ``/v1/tokens`` routes, the admin routes (``/v1/admin/tokens``,
``/v1/admin/users``) and the MCP OAuth bootstrap (``/v1/oauth/token``) all
mint, list, revoke and delete PATs through this class, so each rule and its
audit record exists once. An owner manages only their own tokens; the admin
views check their platform permission themselves, independently of any
route dependency.

Two mint methods keep two naming rules on purpose: ``mint`` is the
portal's ``POST /v1/tokens`` (a duplicate name is a conflict), and
``mint_for_client`` is the OAuth bootstrap (a client-named token that falls
back to the dated default name on a clash). Both build their record the
same way, through ``_new_record``, are held to one mint rate limit per
subject, and write the same ``token.minted`` audit record, whose ``via``
tells them apart.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
from typing import TYPE_CHECKING

import structlog

from af_mcp_broker.audit import AuditRecord, write_audit
from af_mcp_broker.authorization import (
    PLATFORM_TOKENS_REVOKE,
    PLATFORM_USERS_READ,
    get_principal_permissions,
)
from af_mcp_broker.logging import current_request_id
from af_mcp_broker.pat import mint_pat
from af_mcp_broker.token_registry import (
    DuplicateNameError,
    PatMintRateLimitError,
    TokenRecord,
    default_token_name,
)
from af_mcp_broker.tokens.errors import (
    TokenGrantError,
    TokenMintRateLimitedError,
    TokenNameConflictError,
    TokenNotFoundError,
    TokenNotOwnedError,
    TokenPermissionRequiredError,
    TokenStillActiveError,
)
from af_mcp_broker.tokens.views import (
    ClearTokensResponse,
    DeleteTokenResponse,
    MintTokenResponse,
    RevokeAllTokensResponse,
    RevokeTokenResponse,
    TokenSummary,
    iso,
    to_summary,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from af_mcp_broker.authorization import EntitlementPolicy
    from af_mcp_broker.principal import Principal
    from af_mcp_broker.token_registry import TokenRegistry

logger = structlog.get_logger(__name__)

# The note on every PAT the MCP OAuth bootstrap mints.
_BOOTSTRAP_NOTE = "Created automatically when you connected an MCP client."


def _new_record(
    subject: str,
    lookup_id: str,
    secret_hash: str,
    *,
    name: str,
    created_at: float,
    expires_at: float | None,
    note: str | None,
    permission_grant: frozenset[str] | None = None,
) -> TokenRecord:
    """Return a fresh (never used, never revoked) record for a PAT just minted with ``pat.mint_pat``."""
    return TokenRecord(
        lookup_id=lookup_id,
        principal_id=subject,
        secret_hash=secret_hash,
        name=name,
        created_at=created_at,
        expires_at=expires_at,
        revoked_at=None,
        last_used_at=None,
        note=note,
        permission_grant=permission_grant,
    )


class TokenService:
    """The PAT rules over one ``TokenRegistry``, scoped by the calling principal."""

    def __init__(
        self,
        registry: TokenRegistry,
        policy: EntitlementPolicy,
        default_expiry_days: int,
    ) -> None:
        self._registry = registry
        self._policy = policy
        self._default_expiry_days = default_expiry_days

    # -- minting ------------------------------------------------------------

    async def mint(
        self,
        principal: Principal,
        *,
        name: str | None,
        note: str | None,
        expires_in_days: int | None,
        never_expires: bool,
        permissions: list[str] | None,
    ) -> MintTokenResponse:
        """Mint a PAT for *principal*, returning its plaintext exactly once.

        *expires_in_days* None means the configured default; *never_expires*
        is the explicit opt-in for a PAT without expiry. *permissions* None
        mints an identity PAT; a list mints a permission PAT limited to it.
        """
        await self._check_mint_rate_limit(principal.subject)

        # Permission PAT grant (issue #144 step 4) -- see MintTokenRequest
        # .permissions's docstring for why this check is advisory-only: it
        # exists purely to name the offending permissions in a clear error
        # right now, never as the sole thing preventing escalation. Enforcement
        # is the intersection get_principal_permissions performs against the
        # caller's CURRENT permissions on every request, which does not
        # consult this check at all.
        permission_grant: frozenset[str] | None = None
        if permissions is not None:
            requested = frozenset(permissions)
            current_caps = get_principal_permissions(principal, self._policy)
            missing = sorted(requested - current_caps)
            if missing:
                raise TokenGrantError(missing)
            permission_grant = requested

        plaintext, lookup_id, secret_hash = mint_pat()
        now = time.time()

        if never_expires:
            expires_at: float | None = None
            logger.warning(
                "tokens.pat_minted_without_expiry",
                subject=principal.subject,
                lookup_id=lookup_id,
            )
        else:
            days = (
                expires_in_days
                if expires_in_days is not None
                else self._default_expiry_days
            )
            expires_at = now + days * 86400

        token_name = (name or "").strip() or default_token_name(lookup_id, now)
        token_note = (note or "").strip() or None

        try:
            await self._registry.put(
                _new_record(
                    principal.subject,
                    lookup_id,
                    secret_hash,
                    name=token_name,
                    created_at=now,
                    expires_at=expires_at,
                    note=token_note,
                    permission_grant=permission_grant,
                )
            )
        except DuplicateNameError as exc:
            logger.warning(
                "tokens.mint_duplicate_name", subject=principal.subject, name=token_name
            )
            raise TokenNameConflictError(str(exc)) from exc
        await self._record_mint(
            principal.subject,
            principal.uid,
            lookup_id,
            name=token_name,
            expires_at=expires_at,
            via="api",
        )

        return MintTokenResponse(
            token=plaintext,
            lookup_id=lookup_id,
            created_at=iso(now),
            expires_at=iso(expires_at) if expires_at is not None else None,
            name=token_name,
            note=token_note,
            permission_grant=sorted(permission_grant)
            if permission_grant is not None
            else None,
        )

    async def mint_for_client(self, subject: str, client_name: str | None) -> str:
        """Mint a fresh PAT for *subject* at the end of the MCP OAuth bootstrap and return its plaintext.

        Takes the subject Keycloak vouched for, not a ``Principal``: the
        bootstrap has only the login's ``sub``. Always mints a *new* PAT
        (issue #140's "create a new PAT per successful bootstrap rather than
        reusing one" decision) -- never looks up or reuses an existing
        record for this principal. The name prefers the MCP client's own
        CIMD ``client_name`` (issue #140's "sensible default name"), falling
        back to the standard dated default when absent. Held to the same
        mint rate limit as ``mint``, and refused before anything is minted.
        """
        await self._check_mint_rate_limit(subject)

        plaintext, lookup_id, secret_hash = mint_pat()
        now = time.time()
        record = _new_record(
            subject,
            lookup_id,
            secret_hash,
            name=client_name or default_token_name(lookup_id, now),
            created_at=now,
            expires_at=now + self._default_expiry_days * 86400,
            note=_BOOTSTRAP_NOTE,
        )
        try:
            await self._registry.put(record)
        except DuplicateNameError:
            # The client-name candidate collided with an existing live PAT for
            # this principal (e.g. a second bootstrap from the same MCP client) --
            # retry with the guaranteed-unique dated default rather than failing
            # the whole flow over a cosmetic name clash.
            record = dataclasses.replace(
                record, name=default_token_name(lookup_id, now)
            )
            await self._registry.put(record)
        logger.info("mcp_oauth.pat_minted", lookup_id=lookup_id, subject=subject)
        # The bootstrap has only the login's subject, so no POSIX uid.
        await self._record_mint(
            subject,
            None,
            lookup_id,
            name=record.name,
            expires_at=record.expires_at,
            via="oauth_bootstrap",
        )
        return plaintext

    # -- the owner's own tokens ---------------------------------------------

    async def list_own(self, principal: Principal) -> list[TokenSummary]:
        """List every PAT *principal* owns, whichever path minted it; revoked rows stay listed with ``revoked_at`` set."""
        rows = await self._registry.list_for_principal(principal.subject)
        return [to_summary(r) for r in rows]

    async def revoke_own(
        self, principal: Principal, lookup_id: str
    ) -> RevokeTokenResponse:
        """Revoke *principal*'s own PAT *lookup_id*, keeping its row as a tombstone."""
        await self._require_owner(principal, lookup_id)

        record = await self._registry.revoke(principal.subject, lookup_id)
        if record is None:  # pragma: no cover - guarded by the ownership check above
            raise TokenNotFoundError

        await self._audit(
            principal, "token.revoked", lookup_id, args_summary=f"lookup_id={lookup_id}"
        )

        return RevokeTokenResponse(lookup_id=lookup_id, revoked=True)

    async def delete_own_record(
        self, principal: Principal, lookup_id: str
    ) -> DeleteTokenResponse:
        """Delete the row of *principal*'s own revoked or expired PAT *lookup_id*; an active one is refused."""
        await self._require_owner(principal, lookup_id)

        # A record only ever moves from active to inactive, so an inactive record
        # read here is still inactive when delete_inactive() runs.
        record = await self._registry.get(principal.subject, lookup_id)
        if record is None:
            raise TokenNotFoundError
        if record.is_active(time.time()):
            raise TokenStillActiveError

        deleted = await self._registry.delete_inactive(
            principal.subject, frozenset({lookup_id})
        )
        if deleted:
            await self._audit(
                principal,
                "token.deleted",
                lookup_id,
                args_summary=f"lookup_id={lookup_id}",
            )
        return DeleteTokenResponse(lookup_id=lookup_id, deleted=True)

    async def clear_own_inactive(self, principal: Principal) -> ClearTokensResponse:
        """Delete every revoked or expired row *principal* owns; active tokens are never touched."""
        deleted = await self._registry.delete_inactive(principal.subject)
        for lookup_id in deleted:
            await self._audit(
                principal,
                "token.deleted",
                lookup_id,
                args_summary=f"lookup_id={lookup_id}",
            )
        return ClearTokensResponse(deleted=len(deleted))

    # -- admin views ----------------------------------------------------------

    async def list_tokens_of(
        self, principal: Principal, subject: str
    ) -> list[TokenSummary]:
        """List *subject*'s PATs (``platform:users:read``)."""
        self._require(principal, PLATFORM_USERS_READ)
        rows = await self._registry.list_for_principal(subject)
        return [to_summary(r) for r in rows]

    async def revoke_token_of_anyone(
        self, principal: Principal, lookup_id: str
    ) -> RevokeTokenResponse:
        """Revoke PAT *lookup_id* whoever owns it (``platform:tokens:revoke``); the audit record names the owner."""
        self._require(principal, PLATFORM_TOKENS_REVOKE)

        # The owner is resolved from the lookup index rather than taken from the
        # caller, which is what lets an admin revoke a token they do not own.
        owner_principal_id = await self._registry.owner_principal_id(lookup_id)
        if owner_principal_id is None:
            raise TokenNotFoundError

        record = await self._registry.revoke(owner_principal_id, lookup_id)
        if record is None:
            raise TokenNotFoundError

        await self._audit_admin_revocation(principal, lookup_id, owner_principal_id)
        return RevokeTokenResponse(lookup_id=lookup_id, revoked=True)

    async def revoke_all_tokens_of(
        self, principal: Principal, subject: str
    ) -> RevokeAllTokensResponse:
        """Revoke every active PAT of *subject* in one write (``platform:tokens:revoke``)."""
        self._require(principal, PLATFORM_TOKENS_REVOKE)

        records = await self._registry.revoke_all(subject)
        for record in records:
            await self._audit_admin_revocation(principal, record.lookup_id, subject)
        return RevokeAllTokensResponse(
            subject=subject, revoked=[r.lookup_id for r in records]
        )

    async def active_token_counts(
        self, principal: Principal, subjects: Sequence[str]
    ) -> list[int]:
        """Return how many neither revoked nor expired PATs each of *subjects* holds, in order (``platform:users:read``)."""
        self._require(principal, PLATFORM_USERS_READ)
        # One registry read per subject.
        token_lists = await asyncio.gather(
            *(self._registry.list_for_principal(subject) for subject in subjects)
        )
        now = time.time()
        return [sum(1 for t in tokens if t.is_active(now)) for tokens in token_lists]

    # -- rules and audit ------------------------------------------------------

    async def _require_owner(self, principal: Principal, lookup_id: str) -> None:
        """Refuse unless PAT *lookup_id* exists and belongs to *principal*.

        owner_principal_id() distinguishes "unknown token" (404) from "exists
        but belongs to someone else" (403) without a principal-scoped lookup
        first -- see token_registry.TokenRegistryBackend.owner_principal_id.
        """
        owner_principal_id = await self._registry.owner_principal_id(lookup_id)
        if owner_principal_id is None:
            raise TokenNotFoundError
        if owner_principal_id != principal.subject:
            raise TokenNotOwnedError

    def _require(self, principal: Principal, permission: str) -> None:
        """Refuse *principal* unless it holds *permission*."""
        if permission not in get_principal_permissions(principal, self._policy):
            raise TokenPermissionRequiredError(permission)

    async def _audit_admin_revocation(
        self, admin: Principal, lookup_id: str, owner_subject: str
    ) -> None:
        """Audit an admin's revocation: the admin is the actor, the owner goes in ``args_summary``."""
        await self._audit(
            admin,
            "token.revoked",
            lookup_id,
            args_summary=f"lookup_id={lookup_id} subject={owner_subject} by_admin=true",
        )

    async def _check_mint_rate_limit(self, subject: str) -> None:
        """Refuse a mint once *subject* has used up the hourly PAT mint cap, whichever path minted."""
        try:
            await self._registry.check_mint_rate_limit(subject)
        except PatMintRateLimitError as exc:
            raise TokenMintRateLimitedError(
                str(exc), retry_after_seconds=exc.retry_after_seconds
            ) from exc

    async def _record_mint(
        self,
        subject: str,
        uid: int | None,
        lookup_id: str,
        *,
        name: str,
        expires_at: float | None,
        via: str,
    ) -> None:
        """Count a stored PAT against *subject*'s mint cap and write its ``token.minted`` record; *via* names the mint path (``api`` or ``oauth_bootstrap``)."""
        await self._registry.record_mint(subject)
        # Log lookup_id-only — never the token itself.
        await self._write_audit(
            subject,
            uid,
            "token.minted",
            lookup_id,
            args_summary=f"lookup_id={lookup_id} name={name!r} never_expires={expires_at is None} via={via}",
        )

    async def _audit(
        self, principal: Principal, action: str, lookup_id: str, args_summary: str
    ) -> None:
        """Write the audit record of a PAT state change by *principal*."""
        await self._write_audit(
            principal.subject, principal.uid, action, lookup_id, args_summary
        )

    async def _write_audit(
        self,
        subject: str,
        uid: int | None,
        action: str,
        lookup_id: str,
        args_summary: str,
    ) -> None:
        """Write the audit record of a PAT state change by *subject*."""
        await write_audit(
            AuditRecord(
                subject=subject,
                uid=uid,
                permission="tokens",
                target="mcp-gateway",
                action=action,
                action_type="state_change",
                args_summary=args_summary,
                timestamp=time.time(),
                request_id=current_request_id(),
                token_id=lookup_id,
                audit_id=lookup_id,
            )
        )
