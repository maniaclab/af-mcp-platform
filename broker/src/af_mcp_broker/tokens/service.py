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

The bootstrap mints only for a client the user approved on the consent
screen, so this service also keeps those approvals
(``client_authorizations.py``): it validates and stores them, lists them
with their live PAT counts, and revokes an app together with every PAT
minted for it.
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
from af_mcp_broker.client_authorizations import ClientAuthorization
from af_mcp_broker.logging import current_request_id
from af_mcp_broker.pat import mint_pat
from af_mcp_broker.token_registry import (
    DuplicateNameError,
    PatMintRateLimitError,
    TokenRecord,
    default_token_name,
)
from af_mcp_broker.tokens.errors import (
    ClientAuthorizationNotFoundError,
    InvalidApprovalError,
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
    ClientAuthorizationsResponse,
    DeleteTokenResponse,
    MintTokenResponse,
    PreviousApproval,
    RevokeAllTokensResponse,
    RevokeClientAuthorizationResponse,
    RevokeTokenResponse,
    TokenSummary,
    iso,
    to_authorization_summary,
    to_previous_approval,
    to_summary,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from af_mcp_broker.authorization import EntitlementPolicy
    from af_mcp_broker.client_authorizations import ClientAuthorizationBackend
    from af_mcp_broker.principal import Principal
    from af_mcp_broker.token_registry import TokenRegistry

logger = structlog.get_logger(__name__)

# The note on every PAT the MCP OAuth bootstrap mints.
_BOOTSTRAP_NOTE = "Created automatically when you connected an MCP client."


def _clean(text: str | None) -> str | None:
    """Return *text* stripped, or None when it is absent or blank."""
    return (text or "").strip() or None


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
    client_id: str | None = None,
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
        client_id=client_id,
    )


class TokenService:
    """The PAT rules over one ``TokenRegistry``, scoped by the calling principal."""

    def __init__(
        self,
        registry: TokenRegistry,
        policy: EntitlementPolicy,
        default_expiry_days: int,
        client_authorizations: ClientAuthorizationBackend,
    ) -> None:
        self._registry = registry
        self._policy = policy
        self._default_expiry_days = default_expiry_days
        self._client_authorizations = client_authorizations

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
            permission_grant = self._check_grant(principal, permissions)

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

        token_name = _clean(name) or default_token_name(lookup_id, now)
        token_note = _clean(note)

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
            permission_grant=permission_grant,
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

    async def mint_for_client(
        self,
        subject: str,
        *,
        client_id: str,
        client_name: str | None,
        permissions: frozenset[str],
        expires_in_days: int,
        name: str | None = None,
        note: str | None = None,
    ) -> str:
        """Mint a fresh permission PAT for *subject* at the end of the MCP OAuth bootstrap and return its plaintext.

        Takes the subject that approved the client on the consent screen, not
        a ``Principal``: the token endpoint has only the code's record.
        *permissions* and *expires_in_days* are what that approval chose, and
        the record carries *client_id* so revoking the app finds this PAT.
        Always mints a *new* PAT (issue #140's "create a new PAT per
        successful bootstrap rather than reusing one" decision) -- never
        looks up or reuses an existing record for this principal. The name
        is *name*, the one the user chose on the consent screen; without one
        it is the MCP client's own CIMD ``client_name`` (issue #140's
        "sensible default name"), falling back to the standard dated default
        when absent. *note* is the user's note, or ``_BOOTSTRAP_NOTE``
        without one. Held to the same mint rate limit as ``mint``, and
        refused before anything is minted.
        """
        await self._check_mint_rate_limit(subject)

        plaintext, lookup_id, secret_hash = mint_pat()
        now = time.time()
        record = _new_record(
            subject,
            lookup_id,
            secret_hash,
            name=_clean(name) or client_name or default_token_name(lookup_id, now),
            created_at=now,
            expires_at=now + expires_in_days * 86400,
            note=_clean(note) or _BOOTSTRAP_NOTE,
            permission_grant=permissions,
            client_id=client_id,
        )
        try:
            await self._registry.put(record)
        except DuplicateNameError:
            # The client-name candidate collided with an existing live PAT for
            # this principal (e.g. a second bootstrap from the same MCP client) --
            # retry with the guaranteed-unique dated default rather than failing
            # the whole flow over a cosmetic name clash. A name the user chose
            # was checked at consent (check_client_token_name), so it collides
            # here only when another PAT took it in between; the user cannot
            # correct it at this point, so it falls back the same way.
            record = dataclasses.replace(
                record, name=default_token_name(lookup_id, now)
            )
            await self._registry.put(record)
        logger.info(
            "mcp_oauth.pat_minted",
            lookup_id=lookup_id,
            subject=subject,
            client_id=client_id,
        )
        # The bootstrap has only the approver's subject, so no POSIX uid.
        await self._record_mint(
            subject,
            None,
            lookup_id,
            name=record.name,
            expires_at=record.expires_at,
            permission_grant=record.permission_grant,
            via="oauth_bootstrap",
            client_id=client_id,
        )
        return plaintext

    # -- MCP client approvals -------------------------------------------------

    async def consent_token_name(
        self, principal: Principal, client_name: str | None
    ) -> str | None:
        """Return the PAT name the consent screen pre-fills for a client named *client_name*.

        That is the name ``mint_for_client`` would give the PAT without one
        chosen: *client_name* when none of *principal*'s live PATs holds it.
        Otherwise None: the mint then generates the dated default, which
        depends on the PAT's lookup id and so is not known yet.
        """
        if client_name is None or await self._live_token_holds_name(
            principal.subject, client_name
        ):
            return None
        return client_name

    async def check_client_token_name(
        self, principal: Principal, name: str | None
    ) -> str | None:
        """Check a PAT name *principal* chose on the consent screen and return it stripped, or None when blank.

        A name one of *principal*'s live PATs holds, ignoring case, is
        refused as ``mint`` refuses it, while the user can still change it.
        """
        token_name = _clean(name)
        if token_name is not None and await self._live_token_holds_name(
            principal.subject, token_name
        ):
            logger.info("mcp_oauth.consent.name_conflict", subject=principal.subject)
            raise TokenNameConflictError(
                str(DuplicateNameError(principal.subject, token_name))
            )
        return token_name

    async def _live_token_holds_name(self, subject: str, name: str) -> bool:
        now = time.time()
        return any(
            record.holds_name(name, now)
            for record in await self._registry.list_for_principal(subject)
        )

    def validate_approval(
        self, principal: Principal, permissions: list[str], expires_in_days: int
    ) -> frozenset[str]:
        """Check an approval *principal* is about to give an MCP client and return its grant.

        The grant must name at least one permission, every one of which
        *principal* currently holds (the same advisory check as ``mint``),
        and the lifetime runs from one day to the configured default: the
        consent screen never offers a never-expiring PAT.
        """
        if not permissions:
            raise InvalidApprovalError("Choose at least one permission to approve.")
        if not 1 <= expires_in_days <= self._default_expiry_days:
            raise InvalidApprovalError(
                f"expires_in_days must be between 1 and {self._default_expiry_days}."
            )
        return self._check_grant(principal, permissions)

    async def approve_client(
        self,
        principal: Principal,
        *,
        client_id: str,
        client_name: str | None,
        permissions: frozenset[str],
        expires_in_days: int,
    ) -> None:
        """Store *principal*'s approval of *client_id*, replacing an earlier one; *permissions* comes from ``validate_approval``."""
        await self._client_authorizations.put(
            ClientAuthorization(
                subject=principal.subject,
                client_id=client_id,
                client_name=client_name,
                permissions=permissions,
                expires_in_days=expires_in_days,
                approved_at=time.time(),
            )
        )
        logger.info(
            "mcp_oauth.consent.approved",
            subject=principal.subject,
            client_id=client_id,
            permission_count=len(permissions),
            expires_in_days=expires_in_days,
        )

    async def previous_approval(
        self, principal: Principal, client_id: str
    ) -> PreviousApproval | None:
        """Return *principal*'s stored approval of *client_id* for the consent screen, or None."""
        authorization = await self._client_authorizations.get(
            principal.subject, client_id
        )
        return to_previous_approval(authorization) if authorization else None

    async def list_client_authorizations(
        self, principal: Principal
    ) -> ClientAuthorizationsResponse:
        """List the MCP clients *principal* has approved, each with its live PAT count."""
        return await self._authorizations_of(principal.subject)

    async def revoke_client_authorization(
        self, principal: Principal, client_id: str
    ) -> RevokeClientAuthorizationResponse:
        """Forget *principal*'s approval of *client_id* and revoke every live PAT minted for it."""
        return await self._revoke_client(principal, principal.subject, client_id)

    async def list_client_authorizations_of(
        self, principal: Principal, subject: str
    ) -> ClientAuthorizationsResponse:
        """List *subject*'s approved MCP clients (``platform:users:read``)."""
        self._require(principal, PLATFORM_USERS_READ)
        return await self._authorizations_of(subject)

    async def revoke_client_authorization_of(
        self, principal: Principal, subject: str, client_id: str
    ) -> RevokeClientAuthorizationResponse:
        """Revoke *subject*'s approval of *client_id* and its PATs (``platform:tokens:revoke``)."""
        self._require(principal, PLATFORM_TOKENS_REVOKE)
        return await self._revoke_client(principal, subject, client_id)

    async def _authorizations_of(self, subject: str) -> ClientAuthorizationsResponse:
        authorizations = await self._client_authorizations.list_for_subject(subject)
        tokens = await self._registry.list_for_principal(subject)
        now = time.time()
        return ClientAuthorizationsResponse(
            authorizations=[
                to_authorization_summary(
                    authorization,
                    sum(
                        1
                        for t in tokens
                        if t.client_id == authorization.client_id and t.is_active(now)
                    ),
                )
                for authorization in authorizations
            ]
        )

    async def _revoke_client(
        self, actor: Principal, subject: str, client_id: str
    ) -> RevokeClientAuthorizationResponse:
        """Delete *subject*'s approval of *client_id*, then revoke its live PATs, auditing each as *actor*."""
        if not await self._client_authorizations.delete(subject, client_id):
            raise ClientAuthorizationNotFoundError
        now = time.time()
        revoked = 0
        for record in await self._registry.list_for_principal(subject):
            if record.client_id != client_id or not record.is_active(now):
                continue
            if await self._registry.revoke(subject, record.lookup_id) is None:
                continue
            revoked += 1
            if actor.subject == subject:
                await self._audit(
                    actor,
                    "token.revoked",
                    record.lookup_id,
                    args_summary=f"lookup_id={record.lookup_id}",
                )
            else:
                await self._audit_admin_revocation(actor, record.lookup_id, subject)
        logger.info(
            "client_authorization.revoked",
            subject=subject,
            client_id=client_id,
            revoked_token_count=revoked,
        )
        return RevokeClientAuthorizationResponse(
            client_id=client_id, revoked_token_count=revoked
        )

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

    def _check_grant(
        self, principal: Principal, permissions: list[str]
    ) -> frozenset[str]:
        """Return *permissions* as a grant, refusing any *principal* does not currently hold.

        Advisory only, for a clear error naming the offending permissions:
        enforcement is the intersection ``get_principal_permissions``
        performs against the principal's current permissions on every
        request, which does not consult this check.
        """
        requested = frozenset(permissions)
        missing = sorted(requested - get_principal_permissions(principal, self._policy))
        if missing:
            raise TokenGrantError(missing)
        return requested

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
        permission_grant: frozenset[str] | None,
        via: str,
        client_id: str | None = None,
    ) -> None:
        """Count a stored PAT against *subject*'s mint cap and write its ``token.minted`` record; *via* names the mint path (``api`` or ``oauth_bootstrap``), and *client_id* the MCP client a bootstrap PAT was minted for."""
        await self._registry.record_mint(subject)
        # The minted PAT's own grant and expiry go in args_summary, not in
        # AuditRecord.permission_grant: that field is the calling PAT's
        # restriction, and a mint has no calling PAT. "all" is an identity
        # PAT (no restriction), "none" a permission PAT granted nothing.
        if permission_grant is None:
            permissions = "all"
        else:
            permissions = ",".join(sorted(permission_grant)) or "none"
        expiry = iso(expires_at) if expires_at is not None else "none"
        args_summary = (
            f"lookup_id={lookup_id} name={name!r} never_expires={expires_at is None} "
            f"expires_at={expiry} permissions={permissions} via={via}"
        )
        if client_id is not None:
            args_summary += f" client_id={client_id}"
        # Log lookup_id-only — never the token itself.
        await self._write_audit(
            subject, uid, "token.minted", lookup_id, args_summary=args_summary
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
