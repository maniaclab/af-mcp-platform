"""The credential routes' service layer (issue #609): per-target provider lookup and the backend-facing redeem flows.

The ``/v1`` credential routes (``api/credentials.py``) parse the request,
authenticate the caller, and call this service. Every route that mints,
links or revokes for a target resolves its provider here, and the three
redeem routes (``POST /v1/credentials/{x509,krb5,servicex}/redeem``) hand
the verified broker identity token's subject, audience, ``uid`` and ``jti``
to the matching ``redeem_*`` method, which maps the audience to a target,
serves the stored credential, renews it hands-free when needed, and writes
the release audit records. Refusals are ``CredentialRequestError``
subclasses, which ``app.py`` maps onto the routes' HTTP responses.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import structlog

from af_mcp_broker.audit.logger import AuditRecord, write_audit
from af_mcp_broker.credentials.errors import (
    CredentialRequestError,
    CredentialTargetNotFoundError,
    Krb5TokenMintError,
    NeedsUnlockError,
    RedeemAudienceNotAllowedError,
    RedeemIdentityUnlinkedError,
    RedeemNothingToReleaseError,
    RedeemRejectedError,
    RedeemUnavailableError,
    ServiceXServiceMintError,
    VomsServiceMintError,
    VomsServiceRejectedError,
)
from af_mcp_broker.credentials.krb5 import KrbTokenProvider
from af_mcp_broker.credentials.servicex import ServiceXProvider
from af_mcp_broker.credentials.views import (
    KrbTicketRedeemResponse,
    ProxyRedeemResponse,
    ServiceXRedeemResponse,
    iso,
    krb5_expires_at,
)
from af_mcp_broker.credentials.x509 import X509Provider
from af_mcp_broker.logging import current_request_id

if TYPE_CHECKING:
    from af_mcp_broker.credentials.base import CredentialRegistry, IssuedCredential
    from af_mcp_broker.credentials.servicex_vault import ServiceXToken
    from af_mcp_broker.credentials.x509_vault import X509Proxy

log = structlog.get_logger(__name__)

_REDEEM_MINT_HINT = (
    "No valid x509/VOMS proxy is cached for this account — "
    "mint one at the AF portal and retry."
)

_REDEEM_RELINK_HINT = (
    "The stored Globus passphrase was rejected (changed password?) — the "
    "x509 identity has been unlinked. Re-link it at the AF portal and retry."
)

_KRB5_REDEEM_MINT_HINT = (
    "No Kerberos ticket is cached for this account — "
    "mint one via POST /v1/krb5/ticket and retry."
)

_SERVICEX_REDEEM_MINT_HINT = (
    "No ServiceX refresh token is linked for this account — "
    "link one via POST /v1/servicex/link and retry."
)

_SERVICEX_REDEEM_RELINK_HINT = (
    "The stored ServiceX refresh token was rejected (revoked/expired?) — "
    "the ServiceX identity has been unlinked. Re-link it via "
    "POST /v1/servicex/link and retry."
)

# A redeem route renews a stored credential that has less than this many
# seconds left instead of releasing it (issue #631). A redeemer that keeps
# the credential, such as the AP credmon (it hands its .use file to HTCondor
# and refuses a credential with less than its --min-remaining, 600 s by
# default), would otherwise get the same nearly expired credential back on
# every renewal until it expired. 900 s stays above af-credmon's default plus
# one of its 60 s scans, and far below every kind's lifetime (hours to days),
# so it costs at most one extra mint per lifetime.
REDEEM_MIN_REMAINING_SECONDS = 900


def _log_stored_credential_released(
    *,
    subject: str,
    target: str,
    remaining_seconds: float,
    refusal: CredentialRequestError,
) -> None:
    """Log that a redeem releases a stored credential close to expiry because no fresher one could be obtained.

    *refusal* is what the redeem would have answered with no valid credential
    stored. A renewal that unlinked the identity (``RedeemIdentityUnlinkedError``)
    logs at ``warning`` with ``reason="unlinked"``: the user must re-link
    before the released credential expires. Any other 404 (nothing to renew
    from: an x509 link without a stored passphrase, no renewable ticket or
    keytab) is the expected end of such a credential's life and logs at
    ``info``; any other refusal is a failed renewal and logs at ``warning``.
    """
    if isinstance(refusal, RedeemIdentityUnlinkedError):
        emit, reason = log.warning, "unlinked"
    elif isinstance(refusal, RedeemNothingToReleaseError):
        emit, reason = log.info, "not_renewable"
    else:
        emit, reason = log.warning, "renewal_failed"
    emit(
        "credential_redeem.stored_released",
        subject=subject,
        target=target,
        reason=reason,
        remaining_seconds=int(remaining_seconds),
        detail=str(refusal.detail),
    )


def _release_audit(
    *,
    subject: str,
    uid: Any,
    audience: str,
    jti: str,
    outcome: str,
    args_summary: str,
    error: str | None = None,
    nickname: str | None = None,
) -> AuditRecord:
    """One ``x509_proxy_release`` audit record — shared by every release and every failed renewal so they are shaped identically.

    ``nickname`` is the resolved VOMS nickname of the released proxy (issue
    #199) — supplied only on the success path, where the store record
    carries it; every failure path (no proxy resolved) leaves it null.
    """
    return AuditRecord(
        subject=subject,
        uid=uid,
        permission=None,
        target=audience,
        action="x509_proxy_release",
        action_type="read",
        args_summary=args_summary,
        timestamp=time.time(),
        request_id=current_request_id(),
        jti=jti,
        outcome=outcome,
        error=error,
        nickname=nickname,
    )


async def _redeem_from_vault(
    provider: X509Provider,
    *,
    subject: str,
    audience: str,
    uid: Any,
    jti: str,
) -> ProxyRedeemResponse:
    """Serve the Vault-stored proxy, renewing hands-free when it has expired or is close to expiry.

    The body of ``redeem_x509_proxy``: Vault is authoritative. A proxy that
    has expired, or has less than ``REDEEM_MIN_REMAINING_SECONDS`` left, is
    re-minted with the stored passphrase (``_renew_proxy_hands_free``). When
    that renewal is not possible, a proxy that is still valid is served as
    is; only a caller with no valid proxy gets the renewal's error.
    """
    record = await provider.vault_store.get_proxy(subject)
    renewed = False
    if record is None or record.not_after - time.time() < REDEEM_MIN_REMAINING_SECONDS:
        try:
            record = await _renew_proxy_hands_free(
                provider, subject=subject, audience=audience, uid=uid, jti=jti
            )
            renewed = True
        except CredentialRequestError as exc:
            if record is None:
                raise
            _log_stored_credential_released(
                subject=subject,
                target=audience,
                remaining_seconds=record.not_after - time.time(),
                refusal=exc,
            )

    await write_audit(
        _release_audit(
            subject=subject,
            uid=uid,
            audience=audience,
            jti=jti,
            outcome="success",
            args_summary=(
                f"proxy renewed hands-free and released to backend {audience!r}"
                if renewed
                else f"proxy released to backend {audience!r}"
            ),
            nickname=record.nickname,
        )
    )
    now = time.time()
    return ProxyRedeemResponse(
        pem=record.proxy_pem.get_secret_value(),
        dn=record.dn or "",
        voms_attributes=list(record.voms_attributes),
        expires_at=iso(record.not_after),
        remaining_seconds=max(0, int(record.not_after - now)),
        nickname=record.nickname,
    )


async def _renew_proxy_hands_free(
    provider: X509Provider,
    *,
    subject: str,
    audience: str,
    uid: Any,
    jti: str,
) -> X509Proxy:
    """Re-mint *subject*'s proxy with the stored passphrase, raising the redeem's ``CredentialRequestError`` when that fails.

    Re-minted via ``X509Provider.renew_from_stored_link``; a bad-passphrase
    failure there has already UNLINKED the identity, so the 404 tells the
    user to re-link rather than merely re-mint. Failed renewals write
    ``outcome="error"`` audit records; infra failures keep the link and
    surface as 502.
    """
    try:
        record = await provider.renew_from_stored_link(subject, audience)
    except NeedsUnlockError as exc:
        if exc.reason == "not_linked":
            # Same actionable 404 as "nothing cached".
            raise RedeemNothingToReleaseError(_REDEEM_MINT_HINT) from exc
        await write_audit(
            _release_audit(
                subject=subject,
                uid=uid,
                audience=audience,
                jti=jti,
                outcome="error",
                args_summary="hands-free renewal failed: stored passphrase rejected; identity unlinked",
                error="stored Globus passphrase rejected by voms-token-service",
            )
        )
        raise RedeemIdentityUnlinkedError(_REDEEM_RELINK_HINT) from exc
    except VomsServiceRejectedError as exc:
        # af-mcp-platform#288: safe to relay verbatim (see
        # VomsServiceRejectedError's docstring) -- the link itself is
        # untouched (a stored Globus passphrase isn't what's wrong
        # here), only the proxy mint was rejected, so no unlink.
        await write_audit(
            _release_audit(
                subject=subject,
                uid=uid,
                audience=audience,
                jti=jti,
                outcome="error",
                args_summary="hands-free renewal failed: request rejected by voms-token-service",
                error=exc.detail,
            )
        )
        raise RedeemRejectedError(exc.detail) from exc
    except VomsServiceMintError as exc:
        await write_audit(
            _release_audit(
                subject=subject,
                uid=uid,
                audience=audience,
                jti=jti,
                outcome="error",
                args_summary="hands-free renewal failed: voms-token-service unavailable",
                error=str(exc),
            )
        )
        raise RedeemUnavailableError(
            "Proxy renewal is temporarily unavailable — retry later."
        ) from exc
    return record


async def _renew_ticket_hands_free(
    provider: KrbTokenProvider, *, subject: str, target: str, uid: Any, jti: str
) -> IssuedCredential:
    """Renew or remint *subject*'s ticket with no password (``renew_or_remint``), raising the redeem's ``CredentialRequestError`` when that fails."""
    try:
        cred = await provider.renew_or_remint(
            subject, target, min_remaining_seconds=REDEEM_MIN_REMAINING_SECONDS
        )
    except NeedsUnlockError as exc:
        if exc.reason != "stored_keytab_rejected":
            raise RedeemNothingToReleaseError(_KRB5_REDEEM_MINT_HINT) from exc
        # The stored keytab was rejected and the identity unlinked: the same
        # 404, marked so the release of a still-valid ticket is logged as such.
        await write_audit(
            AuditRecord(
                subject=subject,
                uid=uid,
                permission=None,
                target=target,
                action="krb5_ticket_release",
                action_type="read",
                args_summary="hands-free renewal failed: stored keytab rejected; identity unlinked",
                timestamp=time.time(),
                request_id=current_request_id(),
                jti=jti,
                outcome="error",
                error="stored keytab rejected by krb5-token-service",
            )
        )
        raise RedeemIdentityUnlinkedError(_KRB5_REDEEM_MINT_HINT) from exc
    except Krb5TokenMintError as exc:
        await write_audit(
            AuditRecord(
                subject=subject,
                uid=uid,
                permission=None,
                target=target,
                action="krb5_ticket_release",
                action_type="read",
                args_summary="hands-free renewal/remint failed: krb5-token-service unavailable",
                timestamp=time.time(),
                request_id=current_request_id(),
                jti=jti,
                outcome="error",
                error=str(exc),
            )
        )
        raise RedeemUnavailableError(
            "Kerberos ticket renewal is temporarily unavailable — retry later."
        ) from exc
    return cred


async def _redeem_servicex_hands_free(
    provider: ServiceXProvider, *, subject: str, target: str, uid: Any, jti: str
) -> ServiceXToken:
    """Redeem a fresh access token from *subject*'s stored refresh token (``redeem_from_link``), raising the redeem's ``CredentialRequestError`` when that fails."""
    try:
        record = await provider.redeem_from_link(subject, target)
    except NeedsUnlockError as exc:
        if exc.reason == "not_linked":
            raise RedeemNothingToReleaseError(_SERVICEX_REDEEM_MINT_HINT) from exc
        await write_audit(
            AuditRecord(
                subject=subject,
                uid=uid,
                permission=None,
                target=target,
                action="servicex_token_release",
                action_type="read",
                args_summary="hands-free redeem failed: stored refresh token rejected; identity unlinked",
                timestamp=time.time(),
                request_id=current_request_id(),
                jti=jti,
                outcome="error",
                error="stored ServiceX refresh token rejected by servicex-token-service",
            )
        )
        raise RedeemIdentityUnlinkedError(_SERVICEX_REDEEM_RELINK_HINT) from exc
    except ServiceXServiceMintError as exc:
        await write_audit(
            AuditRecord(
                subject=subject,
                uid=uid,
                permission=None,
                target=target,
                action="servicex_token_release",
                action_type="read",
                args_summary="hands-free redeem failed: servicex-token-service unavailable",
                timestamp=time.time(),
                request_id=current_request_id(),
                jti=jti,
                outcome="error",
                error=str(exc),
            )
        )
        raise RedeemUnavailableError(
            "ServiceX token redemption is temporarily unavailable — retry later."
        ) from exc
    return record


class CredentialRedeemService:
    """Provider lookup per target, and the redeem flows, over the credential registry and the configured targets and audiences.

    *x509_targets*, *krb5_targets* and *servicex_targets* list each kind's
    configured targets, the first being the default; *x509_audiences*,
    *krb5_audiences* and *servicex_audiences* map a broker identity token's
    ``aud`` (a service's ``effective_audience``) back to the target it
    serves.
    """

    def __init__(
        self,
        registry: CredentialRegistry,
        *,
        x509_targets: list[str],
        krb5_targets: list[str],
        servicex_targets: list[str],
        x509_audiences: dict[str, str],
        krb5_audiences: dict[str, str],
        servicex_audiences: dict[str, str],
    ) -> None:
        self._registry = registry
        self._x509_targets = x509_targets
        self._krb5_targets = krb5_targets
        self._servicex_targets = servicex_targets
        self._x509_audiences = x509_audiences
        self._krb5_audiences = krb5_audiences
        self._servicex_audiences = servicex_audiences

    async def x509_provider(self, target: str) -> X509Provider:
        """Resolve the ``X509Provider`` registered for *target*.

        Per-target resolution (not a single app-wide default) because each
        x509 ``identity_providers`` entry constructs its own provider — with
        its own voms-token-service URL/VO in service mode — and the /v1 x509
        surfaces must mint/serve via the entry that actually services the
        requested target.
        """
        try:
            provider = await self._registry.resolve(target)
        except KeyError as exc:
            raise CredentialTargetNotFoundError(
                f"No x509 credential provider is configured for '{target}'"
            ) from exc
        if not isinstance(provider, X509Provider):
            raise CredentialTargetNotFoundError(
                f"Target '{target}' is not an x509 target"
            )
        return provider

    def resolve_x509_target(self, target: str | None) -> str:
        """Return *target*, or the first configured x509 target when it is None."""
        if target is not None:
            return target
        if not self._x509_targets:
            raise CredentialTargetNotFoundError("No x509 target is configured")
        return self._x509_targets[0]

    async def krb5_provider(self, target: str) -> KrbTokenProvider:
        """Resolve the ``KrbTokenProvider`` registered for *target*.

        Mirrors ``x509_provider``: each krb5-token ``identity_providers`` entry
        constructs its own provider with its own krb5-token-service client, so
        the /v1/krb5 surfaces must mint via the entry that actually services the
        requested target.
        """
        try:
            provider = await self._registry.resolve(target)
        except KeyError as exc:
            raise CredentialTargetNotFoundError(
                f"No krb5-token credential provider is configured for '{target}'"
            ) from exc
        if not isinstance(provider, KrbTokenProvider):
            raise CredentialTargetNotFoundError(
                f"Target '{target}' is not a krb5-token target"
            )
        return provider

    def resolve_krb5_target(self, target: str | None) -> str:
        """Return *target*, or the first configured krb5-token target when it is None."""
        if target is not None:
            return target
        if not self._krb5_targets:
            raise CredentialTargetNotFoundError("No krb5-token target is configured")
        return self._krb5_targets[0]

    async def servicex_provider(self, target: str) -> ServiceXProvider:
        """Resolve the ``ServiceXProvider`` registered for *target*.

        Mirrors ``x509_provider``/``krb5_provider``: each servicex-token
        ``identity_providers`` entry constructs its own provider with its own
        servicex-token-service client, so the /v1/servicex surfaces must
        redeem via the entry that actually services the requested target.
        """
        try:
            provider = await self._registry.resolve(target)
        except KeyError as exc:
            raise CredentialTargetNotFoundError(
                f"No servicex-token credential provider is configured for '{target}'"
            ) from exc
        if not isinstance(provider, ServiceXProvider):
            raise CredentialTargetNotFoundError(
                f"Target '{target}' is not a servicex-token target"
            )
        return provider

    def resolve_servicex_target(self, target: str | None) -> str:
        """Return *target*, or the first configured servicex-token target when it is None."""
        if target is not None:
            return target
        if not self._servicex_targets:
            raise CredentialTargetNotFoundError(
                "No servicex-token target is configured"
            )
        return self._servicex_targets[0]

    async def redeem_x509_proxy(
        self, *, subject: str, token_aud: str, uid: Any, jti: str
    ) -> ProxyRedeemResponse:
        """Release *subject*'s Vault-stored VOMS proxy to the x509 backend whose audience is *token_aud*.

        *uid* and *jti* are the verified broker identity token's, recorded on
        every audit record.
        """
        # The token's aud is the service's effective_audience (what the broker
        # mints, issue #257), which can differ from the x509 *target* name the
        # proxy/provider are keyed under. Map it back rather than assuming
        # aud == target name -- that assumption 403'd every renamed x509 backend
        # on 2026-08-27. An aud that maps to no x509 target is genuinely not ours.
        audience = self._x509_audiences.get(token_aud)
        if audience is None:
            await write_audit(
                AuditRecord(
                    subject=subject,
                    uid=uid,
                    permission=None,
                    target=token_aud,
                    action="x509_proxy_release",
                    action_type="read",
                    args_summary="redeem denied: audience is not an x509 target",
                    timestamp=time.time(),
                    request_id=current_request_id(),
                    jti=jti,
                    outcome="denied",
                    error=f"audience {token_aud!r} is not a configured x509 target",
                )
            )
            raise RedeemAudienceNotAllowedError(
                f"Audience {token_aud!r} is not a configured x509 target"
            )

        # Vault is authoritative — serve the stored proxy, renewing hands-free
        # with the stored passphrase when it has expired or is close to expiry
        # (issue #112's Vault-backed linking, issue #631). Resolved per
        # audience: each x509 identity_providers entry has its own provider (and
        # possibly its own voms-token-service), so the redeeming backend's target
        # picks the mint path.
        provider = await self.x509_provider(audience)
        return await _redeem_from_vault(
            provider,
            subject=subject,
            audience=audience,
            uid=uid,
            jti=jti,
        )

    async def redeem_krb5_ticket(
        self, *, subject: str, token_aud: str, uid: Any, jti: str
    ) -> KrbTicketRedeemResponse:
        """Release *subject*'s cached or Vault-stored Kerberos ticket to the krb5 backend whose audience is *token_aud*.

        *uid* and *jti* are the verified broker identity token's, recorded on
        every audit record.
        """
        # Same effective_audience -> target reverse map as x509_audiences above
        # (issue #257) -- the aud a krb5 backend presents may differ from the
        # krb5 target name the ticket/provider are keyed under.
        target = self._krb5_audiences.get(token_aud)
        if target is None:
            # Mirrors redeem_x509_proxy's audience-not-mapped audit exactly
            # (same inline AuditRecord shape, action renamed for krb5) -- this is
            # security-relevant on its own: krb5_audiences is empty until a real
            # services.yaml consumer is configured, so this 403 is the ONLY
            # outcome this route reaches in any deployment without one.
            await write_audit(
                AuditRecord(
                    subject=subject,
                    uid=uid,
                    permission=None,
                    target=token_aud,
                    action="krb5_ticket_release",
                    action_type="read",
                    args_summary="redeem denied: audience is not a krb5 target",
                    timestamp=time.time(),
                    request_id=current_request_id(),
                    jti=jti,
                    outcome="denied",
                    error=f"audience {token_aud!r} is not a configured krb5 target",
                )
            )
            raise RedeemAudienceNotAllowedError(
                f"Audience {token_aud!r} is not a configured krb5 target"
            )

        provider = await self.krb5_provider(target)
        # 0, not peek_ticket's own 300s default -- issue()'s "plenty of runway"
        # buffer is wrong here: this route serves whatever is currently valid,
        # right now, not what has 5 minutes of margin left.
        cred = await provider.peek_ticket(subject, target, min_remaining_seconds=0)
        renewed = False
        if (
            cred is None
            or krb5_expires_at(cred) - time.time() < REDEEM_MIN_REMAINING_SECONDS
        ):
            # af-mcp-platform#286: nothing cached/Vault-fresh doesn't mean
            # nothing is available -- a still-renewable ticket or a linked
            # keytab can produce one hands-free, with no password, exactly like
            # redeem_x509_proxy's own renew_from_stored_link fallback above.
            # Only genuinely nothing (NeedsUnlockError) still 404s with the mint
            # hint. A ticket close to expiry is renewed the same way (issue
            # #631), and served as is when that is not possible.
            try:
                cred = await _renew_ticket_hands_free(
                    provider, subject=subject, target=target, uid=uid, jti=jti
                )
                renewed = True
            except CredentialRequestError as exc:
                if cred is None:
                    raise
                _log_stored_credential_released(
                    subject=subject,
                    target=target,
                    remaining_seconds=krb5_expires_at(cred) - time.time(),
                    refusal=exc,
                )

        payload = cred.payload
        renew_until = payload.get("renew_until")
        now = time.time()

        # Mirrors redeem_x509_proxy's success-path audit (_release_audit's
        # outcome="success" record) -- subject/target/outcome plus resolved
        # principal metadata only, never the ccache material itself.
        await write_audit(
            AuditRecord(
                subject=subject,
                uid=uid,
                permission=None,
                target=target,
                action="krb5_ticket_release",
                action_type="read",
                args_summary=(
                    f"ticket for {payload['principal']!r} renewed hands-free "
                    f"({payload.get('tier')}) and released to backend {target!r}"
                    if renewed
                    else f"ticket for {payload['principal']!r} released to backend {target!r}"
                ),
                timestamp=time.time(),
                request_id=current_request_id(),
                jti=jti,
                outcome="success",
            )
        )

        expires_at = krb5_expires_at(cred)
        return KrbTicketRedeemResponse(
            ccache_b64=payload["ccache_b64"],
            principal=payload["principal"],
            realm=payload["realm"],
            expires_at=iso(expires_at),
            remaining_seconds=max(0, int(expires_at - now)),
            renew_until=iso(renew_until) if renew_until is not None else None,
        )

    async def redeem_servicex_token(
        self, *, subject: str, token_aud: str, uid: Any, jti: str
    ) -> ServiceXRedeemResponse:
        """Release *subject*'s Vault-stored ServiceX access token to the servicex backend whose audience is *token_aud*.

        *uid* and *jti* are the verified broker identity token's, recorded on
        every audit record.
        """
        # Same effective_audience -> target reverse map as x509_audiences/
        # krb5_audiences above (issue #257) -- the aud a servicex backend
        # presents may differ from the servicex target name the token/provider
        # are keyed under.
        target = self._servicex_audiences.get(token_aud)
        if target is None:
            # Mirrors redeem_x509_proxy's/redeem_krb5_ticket's audience-not-
            # mapped audit exactly (same inline AuditRecord shape, action
            # renamed for servicex) -- this is security-relevant on its own:
            # servicex_audiences is empty until a real services.yaml consumer
            # is configured, so this 403 is the ONLY outcome this route reaches
            # in any deployment without one.
            await write_audit(
                AuditRecord(
                    subject=subject,
                    uid=uid,
                    permission=None,
                    target=token_aud,
                    action="servicex_token_release",
                    action_type="read",
                    args_summary="redeem denied: audience is not a servicex target",
                    timestamp=time.time(),
                    request_id=current_request_id(),
                    jti=jti,
                    outcome="denied",
                    error=f"audience {token_aud!r} is not a configured servicex target",
                )
            )
            raise RedeemAudienceNotAllowedError(
                f"Audience {token_aud!r} is not a configured servicex target"
            )

        provider = await self.servicex_provider(target)
        record = await provider.vault_store.get_token(subject)
        renewed = False
        if (
            record is None
            or record.expires_at - time.time() < REDEEM_MIN_REMAINING_SECONDS
        ):
            try:
                record = await _redeem_servicex_hands_free(
                    provider, subject=subject, target=target, uid=uid, jti=jti
                )
                renewed = True
            except CredentialRequestError as exc:
                if record is None:
                    raise
                _log_stored_credential_released(
                    subject=subject,
                    target=target,
                    remaining_seconds=record.expires_at - time.time(),
                    refusal=exc,
                )

        now = time.time()

        await write_audit(
            AuditRecord(
                subject=subject,
                uid=uid,
                permission=None,
                target=target,
                action="servicex_token_release",
                action_type="read",
                args_summary=(
                    f"access token redeemed hands-free and released to backend {target!r}"
                    if renewed
                    else f"access token released to backend {target!r}"
                ),
                timestamp=time.time(),
                request_id=current_request_id(),
                jti=jti,
                outcome="success",
            )
        )

        return ServiceXRedeemResponse(
            access_token=record.access_token.get_secret_value(),
            expires_at=iso(record.expires_at),
            remaining_seconds=max(0, int(record.expires_at - now)),
        )
