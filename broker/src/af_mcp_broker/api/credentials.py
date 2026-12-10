from __future__ import annotations

import time
from typing import TYPE_CHECKING, Annotated, Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, SecretBytes, SecretStr

from af_mcp_broker.api.auth import keycloak_dependency
from af_mcp_broker.api.errors import (
    CorrelatedHTTPException,
    RateLimitedHTTPException,
)
from af_mcp_broker.broker_state import get_broker_state
from af_mcp_broker.credentials.errors import (
    Krb5TokenAccountError,
    Krb5TokenBadCredentialError,
    Krb5TokenInvalidRequestError,
    Krb5TokenMintError,
    Krb5TokenRateLimitedError,
    NeedsUnlockError,
    PosixIdentityRequiredError,
    ServiceXBadRefreshTokenError,
    ServiceXServiceMintError,
    VomsServiceBadPassphraseError,
    VomsServiceMintError,
    VomsServicePreflightError,
    VomsServiceRejectedError,
)
from af_mcp_broker.credentials.views import (
    KrbTicketRedeemResponse,
    ProxyRedeemResponse,
    ServiceXRedeemResponse,
    iso,
    krb5_expires_at,
)
from af_mcp_broker.logging import (
    bind_parent_request_id,
    bind_subject,
)
from af_mcp_broker.principal import Principal
from af_mcp_broker.retry_after import RateLimiter, retry_after_seconds

if TYPE_CHECKING:
    from af_mcp_broker.credentials.redeem import CredentialRedeemService

router = APIRouter(tags=["credentials"])

# Separate from `router`: holds only routes authenticated by an AF Broker
# Identity Token (redeem_x509_proxy below), never a Keycloak token. Mounted
# in api/router.py WITHOUT the maintenance-mode dependency -- that
# dependency resolves its caller via keycloak_dependency to check for
# admin-bypass, and an AF Broker Identity Token can never satisfy that (it
# isn't a Keycloak token and carries no groups), so every backend redeem
# call 401'd as "Invalid or expired token" regardless of maintenance state
# when this router was still folded into the gated one.
backend_router = APIRouter(tags=["credentials"])

# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class ProxyRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    # SecretStr prevents the passphrase from appearing in repr/logs.
    passphrase: SecretStr
    # Which x509 target to mint for; defaults to the first configured x509 target.
    target: str | None = None
    # Custody consent: True — store the passphrase in Vault for hands-free
    # renewal (the default); False — mint and store the proxy but never
    # persist the passphrase, so the link lasts exactly the proxy's validity
    # window.
    remember: bool = True


class ProxyMetadata(BaseModel):
    model_config = ConfigDict(frozen=True)

    target: str
    dn: str
    voms_attributes: list[str]
    expires_at: str  # ISO-8601
    remaining_seconds: int
    # PEM is intentionally absent — the proxy is stored server-side.


class KrbTicketRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    # Both optional so the portal can attempt a hands-free mint first --
    # `issue()`'s tiers 1-4 (cache, Vault repopulation, renew, keytab
    # remint) may already produce a ticket with no credential at all, and a
    # linked-but-nothing-cached caller who supplies neither field simply
    # hits tier 4 or, failing that, `NeedsUnlockError` (mapped to 409 below,
    # telling the caller a live password is actually needed this time).
    # SecretStr prevents the CERN password from appearing in repr/logs.
    username: str | None = None
    password: SecretStr | None = None
    # Which krb5-token target to mint for; defaults to the first configured
    # krb5-token target.
    target: str | None = None
    lifetime: str | None = None
    renewable_lifetime: str | None = None


class KrbKeytabLinkRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    username: str
    # Base64-encoded raw keytab bytes. The user generates this themselves
    # (e.g. on lxplus via `cern-get-keytab --keytab <user>.keytab --user`)
    # -- the broker cannot generate one itself; see krb5.py's module
    # docstring for why. SecretStr for the same reason KrbTicketRequest.password
    # is: a keytab is durable key material, at least as sensitive as a
    # one-time password, and must not appear in reprs/logs/schemas.
    keytab_b64: SecretStr
    target: str | None = None
    lifetime: str | None = None
    renewable_lifetime: str | None = None


class KrbTicketMetadata(BaseModel):
    model_config = ConfigDict(frozen=True)

    target: str
    principal: str
    realm: str
    expires_at: str  # ISO-8601
    remaining_seconds: int
    renew_until: str | None = None  # ISO-8601, null if not renewable
    # ccache_b64 is intentionally absent -- the ticket is cached server-side
    # (same "credentials never transit to the client" rule as x509's PEM).
    # How the returned ticket was actually obtained -- KrbTokenProvider's
    # own IssuedCredential.payload["tier"], carried through verbatim so the
    # portal can tell "already had a valid one" (cache/vault) apart from
    # "just renewed/reminted it for you" (tier renew, keytab_remint or password_mint)
    # after a "Refresh ticket" click, rather than every outcome looking the
    # same. None only for a ticket minted before this field existed.
    source: str | None = None


class ProxyCacheStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    cached: bool
    dn: str | None = None
    voms_attributes: list[str] = []
    expires_at: str | None = None
    remaining_seconds: int | None = None
    # VOMS nickname attribute (issue #191) — same field as
    # ProxyRedeemResponse.nickname. Lets the portal show the resolved
    # CERN/Rucio account for the user to visually confirm.
    nickname: str | None = None


class ServiceXLinkRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    # SecretStr prevents the refresh token from appearing in repr/logs.
    refresh_token: SecretStr
    # Which servicex-token target to link for; defaults to the first
    # configured servicex-token target.
    target: str | None = None


class ServiceXTokenMetadata(BaseModel):
    model_config = ConfigDict(frozen=True)

    target: str
    expires_at: str  # ISO-8601
    remaining_seconds: int
    # access_token is intentionally absent — the token is stored server-side.


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _credentials(request: Request) -> CredentialRedeemService:
    """Return the credential service: per-target provider lookup and the redeem flows."""
    return get_broker_state(request).credential_redeem


def _bind_parent_request_id(claims: dict[str, Any]) -> None:
    """Log the rest of a redeem request under its minting tool call's id.

    A broker identity token's ``rid`` is the ``request_id`` of the client
    request the broker minted it for. Bound as ``parent_request_id``, it lands
    on every line of the redeem, the credential-release audit line included,
    while ``jti`` keeps the token's id. A token minted outside a
    client request has no ``rid``.
    """
    if rid := claims.get("rid"):
        bind_parent_request_id(rid)


def _alias_for_target(request: Request, target: str) -> str | None:
    """Return the identity-provider entry alias serving *target*, if any."""
    target_to_alias: dict[str, str] = get_broker_state(request).target_to_alias
    return target_to_alias.get(target)


def _notify_identity_linked(request: Request, subject: str, target: str) -> None:
    """Tell the credential cache that *subject* just completed a link through *target*'s identity-provider entry."""
    state = get_broker_state(request)
    state.credential_cache.notify_identity_linked(
        subject, _alias_for_target(request, target), state.identity_provider_configs
    )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.delete(
    "/credential",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Burn cached credentials",
)
async def delete_credential(
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
) -> None:
    await get_broker_state(request).credential_cache.revoke_all(principal.subject)


@router.post(
    "/x509/proxy",
    response_model=ProxyMetadata,
    status_code=status.HTTP_201_CREATED,
    summary="Generate and cache a VOMS proxy",
)
async def create_proxy(
    body: ProxyRequest,
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
) -> ProxyMetadata:
    target = _credentials(request).resolve_x509_target(body.target)
    provider = await _credentials(request).x509_provider(target)
    passphrase = SecretBytes(body.passphrase.get_secret_value().encode())
    try:
        await provider.issue(
            principal, target, passphrase=passphrase, remember=body.remember
        )
    except PosixIdentityRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    # A bad passphrase is the caller's 400 to fix; a service infra failure is
    # a 502 that must not read as "wrong passphrase".
    except VomsServiceBadPassphraseError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    # af-mcp-platform#288: user-actionable and safe to relay verbatim (see
    # VomsServiceRejectedError's docstring) -- must be checked before the
    # generic VomsServiceMintError catch-all below, which this is NOT an
    # instance of, but ordering matches how the two are conceptually paired
    # (both distinguish a specific cause from "retry later").
    except VomsServiceRejectedError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=exc.detail,
        ) from exc
    except VomsServiceMintError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Proxy minting is temporarily unavailable — retry later.",
        ) from exc

    _notify_identity_linked(request, principal.subject, target)
    meta = get_broker_state(request).credential_cache.get_proxy_meta(
        principal.subject, target
    )
    if meta is None:  # pragma: no cover - mint succeeded but nothing cached
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Proxy minted but no metadata was cached",
        )
    return ProxyMetadata(
        target=target,
        dn=meta.dn,
        voms_attributes=meta.voms_attributes,
        expires_at=iso(meta.not_after),
        remaining_seconds=max(0, int(meta.not_after - time.time())),
    )


@router.post(
    "/servicex/link",
    response_model=ServiceXTokenMetadata,
    status_code=status.HTTP_201_CREATED,
    summary="Link a ServiceX personal refresh token",
)
async def link_servicex(
    body: ServiceXLinkRequest,
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
) -> ServiceXTokenMetadata:
    """Store *principal*'s ServiceX personal refresh token, verified with one redeem first.

    A bad refresh token is never persisted: ``ServiceXProvider.link`` redeems
    once before writing anything to Vault, so a rejected token surfaces as a
    400 here rather than a silently-stored, never-usable link.
    """
    target = _credentials(request).resolve_servicex_target(body.target)
    provider = await _credentials(request).servicex_provider(target)
    try:
        await provider.link(principal.subject, body.refresh_token)
    # The broker cannot know why ServiceX rejected the token, so the
    # request_id (also logged, and sent to servicex-token-service as
    # X-Request-ID) is what the user quotes if a fresh token is rejected too.
    except ServiceXBadRefreshTokenError as exc:
        request_id = structlog.contextvars.get_contextvars()["request_id"]
        raise CorrelatedHTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{exc} (ref: {request_id})",
        ) from exc
    except ServiceXServiceMintError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="ServiceX token redemption is temporarily unavailable — retry later.",
        ) from exc

    _notify_identity_linked(request, principal.subject, target)

    record = await provider.vault_store.get_token(principal.subject)
    if record is None:  # pragma: no cover - link succeeded but nothing cached
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="ServiceX token linked but no metadata was cached",
        )
    return ServiceXTokenMetadata(
        target=target,
        expires_at=iso(record.expires_at),
        remaining_seconds=max(0, int(record.expires_at - time.time())),
    )


@router.post(
    "/krb5/ticket",
    response_model=KrbTicketMetadata,
    status_code=status.HTTP_201_CREATED,
    summary="Mint and cache a Kerberos ticket",
)
async def create_krb5_ticket(
    body: KrbTicketRequest,
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
) -> KrbTicketMetadata:
    target = _credentials(request).resolve_krb5_target(body.target)
    provider = await _credentials(request).krb5_provider(target)
    passphrase = (
        SecretBytes(body.password.get_secret_value().encode())
        if body.password is not None
        else None
    )
    try:
        cred = await provider.issue(
            principal,
            target,
            passphrase=passphrase,
            username=body.username,
            lifetime=body.lifetime,
            renewable_lifetime=body.renewable_lifetime,
        )
    except NeedsUnlockError as exc:
        # Only reachable when the caller omitted (or only partially gave)
        # username/password AND none of issue()'s tiers 1-4 (cache, Vault
        # repopulation, renew, keytab remint) could produce a ticket with no
        # credential -- i.e. a genuine hands-free attempt failed. The portal
        # sends this shape first, before ever asking the user for a
        # password; a 409 here tells it to fall back to the password form.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "krb5_unlock_required",
                "unlock_endpoint": exc.unlock_endpoint,
            },
        ) from exc
    except Krb5TokenBadCredentialError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    except Krb5TokenAccountError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    except Krb5TokenInvalidRequestError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except Krb5TokenRateLimitedError as exc:
        raise RateLimitedHTTPException(
            str(exc),
            limiter=RateLimiter.KRB5_SERVICE,
            retry_after_seconds=retry_after_seconds(exc.retry_after),
        ) from exc
    except Krb5TokenMintError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Kerberos ticket issuance is temporarily unavailable — retry later.",
        ) from exc

    _notify_identity_linked(request, principal.subject, target)
    payload = cred.payload
    renew_until = payload.get("renew_until")
    expires_at = krb5_expires_at(cred)
    return KrbTicketMetadata(
        target=target,
        principal=payload["principal"],
        realm=payload["realm"],
        expires_at=iso(expires_at),
        remaining_seconds=max(0, int(expires_at - time.time())),
        renew_until=iso(renew_until) if renew_until is not None else None,
        source=payload.get("tier"),
    )


@router.post(
    "/krb5/keytab",
    response_model=KrbTicketMetadata,
    status_code=status.HTTP_201_CREATED,
    summary="Validate and store a user-provided Kerberos keytab",
)
async def link_krb5_keytab(
    body: KrbKeytabLinkRequest,
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
) -> KrbTicketMetadata:
    target = _credentials(request).resolve_krb5_target(body.target)
    provider = await _credentials(request).krb5_provider(target)
    try:
        cred = await provider.link_keytab(
            principal,
            target,
            username=body.username,
            keytab_b64=body.keytab_b64.get_secret_value(),
            lifetime=body.lifetime,
            renewable_lifetime=body.renewable_lifetime,
        )
    except Krb5TokenBadCredentialError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    except Krb5TokenAccountError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    except Krb5TokenInvalidRequestError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except Krb5TokenRateLimitedError as exc:
        raise RateLimitedHTTPException(
            str(exc),
            limiter=RateLimiter.KRB5_SERVICE,
            retry_after_seconds=retry_after_seconds(exc.retry_after),
        ) from exc
    except Krb5TokenMintError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Kerberos ticket issuance is temporarily unavailable — retry later.",
        ) from exc

    _notify_identity_linked(request, principal.subject, target)
    payload = cred.payload
    renew_until = payload.get("renew_until")
    expires_at = krb5_expires_at(cred)
    return KrbTicketMetadata(
        target=target,
        principal=payload["principal"],
        realm=payload["realm"],
        expires_at=iso(expires_at),
        remaining_seconds=max(0, int(expires_at - time.time())),
        renew_until=iso(renew_until) if renew_until is not None else None,
        source=payload.get("tier"),
    )


@router.get(
    "/x509/preflight",
    summary="Grid-certificate readiness checklist",
)
async def x509_preflight(
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
    target: str | None = None,
) -> dict[str, Any]:
    """Proxy voms-token-service's ``GET /v1/preflight/{unixname}`` for the caller.

    Answers "is this user's Globus credential in a state where minting could
    possibly work?" without performing a mint — the portal's x509 card
    renders the per-check table (exists/mode/readable + actionable detail)
    straight from the body, which is passed through verbatim: the checklist
    shape is voms-token-service's contract, not the broker's.

    Resolved per target like every other /v1/x509 route, since each x509
    ``identity_providers`` entry may point at its own service. An
    unreachable or erroring service is a 502.
    """
    resolved = _credentials(request).resolve_x509_target(target)
    provider = await _credentials(request).x509_provider(resolved)
    if principal.unixname is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(
                PosixIdentityRequiredError(resolved, settings=provider.settings)
            ),
        )
    try:
        return await provider.voms_client.preflight(
            subject=principal.subject, unixname=principal.unixname
        )
    except VomsServicePreflightError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                "The grid-certificate checklist is temporarily unavailable "
                "— retry later."
            ),
        ) from exc


@router.get(
    "/x509/proxy/status",
    response_model=ProxyCacheStatus,
    summary="Check proxy cache status",
)
async def proxy_status(
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
    target: str | None = None,
) -> ProxyCacheStatus:
    """Report whether the caller holds a live VOMS proxy for *target*.

    Vault is authoritative — the same rule the redeem path and
    ``/v1/identities``' ``proxy_expires_at`` follow: the in-memory ProxyMeta
    only exists on the replica that minted, so answering from it would make
    this endpoint's answer vary per replica behind round-robin (the portal's
    active/no-proxy ping-pong). An expired Vault proxy reads as absent
    (``get_proxy`` is expiry-aware).
    """
    resolved = _credentials(request).resolve_x509_target(target)
    provider = await _credentials(request).x509_provider(resolved)
    record = await provider.vault_store.get_proxy(principal.subject)
    if record is None:
        return ProxyCacheStatus(cached=False)
    return ProxyCacheStatus(
        cached=True,
        dn=record.dn,
        voms_attributes=list(record.voms_attributes),
        expires_at=iso(record.not_after),
        remaining_seconds=max(0, int(record.not_after - time.time())),
        nickname=record.nickname,
    )


@router.delete(
    "/x509/proxy",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke cached proxy",
)
async def delete_proxy(
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
    target: str | None = None,
) -> None:
    targets = [target] if target is not None else get_broker_state(request).x509_targets
    for tgt in targets:
        provider = await _credentials(request).x509_provider(tgt)
        await provider.revoke(principal, tgt)


@router.delete(
    "/x509/passphrase",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Forget the stored Globus passphrase",
)
async def delete_passphrase(
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
    target: str | None = None,
) -> None:
    """Delete the caller's stored Globus passphrase; any valid proxy stays until it expires.

    Ends hands-free renewal (the link becomes "until-expiry"). The proxy is
    untouched: ``DELETE /v1/x509/proxy`` is the separate act that burns it.
    """
    targets = [target] if target is not None else get_broker_state(request).x509_targets
    for tgt in targets:
        provider = await _credentials(request).x509_provider(tgt)
        await provider.forget_passphrase(principal)


@backend_router.post(
    "/credentials/x509/redeem",
    response_model=ProxyRedeemResponse,
    summary="Redeem the caller's cached x509 proxy (backend-facing)",
)
async def redeem_x509_proxy(request: Request) -> ProxyRedeemResponse:
    """Release the caller's cached VOMS proxy PEM to an x509 backend.

    Authenticated by an AF Broker Identity Token (NOT a Keycloak token): the
    broker verifies its own RS256 signature and requires ``aud`` to be a
    configured x509 target. The path is deliberately under ``/credentials/``
    rather than ``/x509/`` to match the wire contract af-credentials codes
    against (``POST /v1/credentials/x509/redeem``).

    This is the one deliberate exception to "the PEM never leaves the
    broker": scoped to authenticated backend targets, released once per
    request over in-cluster TLS, and audited as a distinct credential-release
    event. Backends must never persist the PEM (see docs/auth.md).
    """
    issuer = get_broker_state(request).broker_token_issuer
    if issuer is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Broker identity tokens are not configured",
        )

    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Bearer token in Authorization header",
        )
    claims = issuer.verify(auth[7:].strip())
    if claims is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired broker identity token",
        )

    subject: str = claims["sub"]
    bind_subject(subject)
    _bind_parent_request_id(claims)
    token_aud: str = claims["aud"]
    jti = claims.get("jti", "")

    return await _credentials(request).redeem_x509_proxy(
        subject=subject, token_aud=token_aud, uid=claims.get("uid"), jti=jti
    )


@backend_router.post(
    "/credentials/krb5/redeem",
    response_model=KrbTicketRedeemResponse,
    summary="Redeem the caller's cached Kerberos ticket (backend-facing)",
)
async def redeem_krb5_ticket(request: Request) -> KrbTicketRedeemResponse:
    """Release the caller's cached Kerberos ccache to a krb5 backend.

    Authenticated by an AF Broker Identity Token (NOT a Keycloak token),
    exactly like ``redeem_x509_proxy`` above: the broker verifies its own
    RS256 signature and requires ``aud`` to be a configured krb5 target. The
    path is deliberately under ``/credentials/`` for the same reason x509's
    is -- to match the wire contract af-credentials codes against
    (``POST /v1/credentials/krb5/redeem``).

    Like ``redeem_x509_proxy``, this serves whatever ``KrbTokenProvider.
    peek_ticket`` finds already cached or Vault-stored, and falls back to a
    hands-free renewal/remint (``renew_or_remint()``, tiers 3-4 -- both
    credential-free) when that finds nothing, before ever 404ing
    (af-mcp-platform#286), or finds a ticket with less than
    ``REDEEM_MIN_REMAINING_SECONDS`` left (issue #631). It still never
    prompts for a CERN password: a synchronous backend-to-backend call has
    no way to obtain one, so a caller with nothing renewable/reminted still
    gets the same actionable 404 as before.
    """
    issuer = get_broker_state(request).broker_token_issuer
    if issuer is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Broker identity tokens are not configured",
        )

    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Bearer token in Authorization header",
        )
    claims = issuer.verify(auth[7:].strip())
    if claims is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired broker identity token",
        )

    subject: str = claims["sub"]
    bind_subject(subject)
    _bind_parent_request_id(claims)
    token_aud: str = claims["aud"]
    jti = claims.get("jti", "")

    return await _credentials(request).redeem_krb5_ticket(
        subject=subject, token_aud=token_aud, uid=claims.get("uid"), jti=jti
    )


@backend_router.post(
    "/credentials/servicex/redeem",
    response_model=ServiceXRedeemResponse,
    summary="Redeem the caller's cached ServiceX access token (backend-facing)",
)
async def redeem_servicex_token(request: Request) -> ServiceXRedeemResponse:
    """Release the caller's cached ServiceX access token to a servicex backend.

    Authenticated by an AF Broker Identity Token (NOT a Keycloak token),
    exactly like ``redeem_x509_proxy``/``redeem_krb5_ticket`` above: the
    broker verifies its own RS256 signature and requires ``aud`` to be a
    configured servicex target. The path is deliberately under
    ``/credentials/`` for the same reason x509's/krb5's is -- to match the
    wire contract a future ``af_credentials`` ServiceX client would code
    against (``POST /v1/credentials/servicex/redeem`` -- see
    af-mcp-platform#295).

    Serves the Vault-stored access token if it has at least
    ``REDEEM_MIN_REMAINING_SECONDS`` left, else redeems hands-free from the
    stored refresh token (``ServiceXProvider.redeem_from_link``) -- no
    principal is available here (only a broker-token subject), which is
    exactly what that method is built for. A still-valid token is served as
    is when that redeem is not possible.
    """
    issuer = get_broker_state(request).broker_token_issuer
    if issuer is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Broker identity tokens are not configured",
        )

    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Bearer token in Authorization header",
        )
    claims = issuer.verify(auth[7:].strip())
    if claims is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired broker identity token",
        )

    subject: str = claims["sub"]
    bind_subject(subject)
    _bind_parent_request_id(claims)
    token_aud: str = claims["aud"]
    jti = claims.get("jti", "")

    return await _credentials(request).redeem_servicex_token(
        subject=subject, token_aud=token_aud, uid=claims.get("uid"), jti=jti
    )
