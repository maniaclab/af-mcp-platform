from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar

import structlog

if TYPE_CHECKING:
    from pydantic import SecretBytes

    from af_mcp_broker.principal import Principal

log = structlog.get_logger(__name__)


class CredentialKind(StrEnum):
    BEARER = "bearer"
    # A deliverable proxy persisted in Vault (issue #112 roadmap step 2's
    # "deliverable proxy vs local file path" distinction): no local path —
    # the backend redeems the PEM via POST /v1/credentials/x509/redeem.
    X509_PROXY_REDEEM = "x509_proxy_redeem"
    # A Kerberos credential cache (ccache), base64-encoded in the payload.
    # No aggregator delivery branch exists -- issue #274 covers only the
    # provider-type plumbing; the downstream aggregator.services consumer is
    # a separate decision (see the provider-type's own docs).
    KRB5_CCACHE = "krb5_ccache"
    # A ServiceX access token persisted in Vault (issue #295): no local
    # file, redeemed by the backend via POST /v1/credentials/servicex/redeem
    # -- same "deliverable, not local" shape as X509_PROXY_REDEEM.
    SERVICEX_ACCESS_TOKEN_REDEEM = "servicex_access_token_redeem"  # noqa: S105 -- credential-kind identifier, not a secret


class ExecutionModel(StrEnum):
    DELEGATED = "delegated"


@dataclass(frozen=True)
class IssuedCredential:
    """A resolved credential ready for server-side injection.

    Credentials NEVER transit to the LLM or client — they are injected
    server-side by the broker when forwarding requests to a target service.
    The payload for x509 holds only a handle reference, never the
    raw key material or passphrase.
    """

    cred_class: str  # "oidc_native" | "user_x509" | ... (each provider's cred_class)
    target: str
    kind: CredentialKind
    # epoch seconds (UTC); None when the issuing AS reported no expiry
    # (non-expiring oauth21 tokens, issue #344)
    expires_at: float | None
    # Illustrative payload shape per kind (documentation, not code):
    # bearer: {"access_token": ..., "token_type": "Bearer"}  # noqa: ERA001
    # x509 (proxy_redeem): {"proxy_handle": ..., "delivery": "redeem"}
    # krb5_ccache: {"ccache_b64": ..., "principal": ..., "realm": ..., "renew_until": float | None}  # noqa: ERA001
    # servicex_access_token_redeem: {"delivery": "redeem"}  # noqa: ERA001
    payload: dict
    audit_id: str
    source: str  # which provider backend produced this credential
    execution_model: ExecutionModel


class CredentialProvider(ABC):
    """Abstract base for all credential providers.

    Subclasses declare their ``cred_class`` and ``execution_model`` as class
    variables so the registry can inspect them without instantiation.
    """

    cred_class: ClassVar[str]
    execution_model: ClassVar[ExecutionModel]

    @abstractmethod
    async def is_linked(self, principal: Principal) -> bool:
        """Whether this principal has completed the external-identity linkage this provider needs to mint a credential.

        Called BEFORE `issue()` to surface a clean 404/403 instead of an
        opaque failure inside `issue()`. Each provider owns the concrete
        check appropriate to its storage backend — Keycloak
        federated_identity for OIDC providers, filesystem presence for
        x509, KV lookup for future providers, etc.

        This is an authoritative check, not a hint: callers gate on it before
        ever calling `issue()`, so a False here must mean the credential
        genuinely cannot be minted yet, not merely "we didn't check."
        """

    # True for a provider that records a backend's rejection of a stored
    # credential itself (``mark_rejected``/``is_rejected``). Its stored state
    # then decides whether the catalog reports "rejected"; for every other
    # provider the catalog falls back to the caller's recorded "unauthorized"
    # listing failure.
    tracks_rejection: ClassVar[bool] = False

    async def is_rejected(self, principal: Principal) -> bool:  # noqa: ARG002 (interface)
        """Whether this principal has a credential stored that a backend rejected, so ``is_linked()`` is False although they did link.

        Lets the catalog tell "linked, but the credential was rejected" from
        "never linked". Default False; a provider that sets
        ``tracks_rejection`` overrides it.
        """
        return False

    async def is_expired(self, principal: Principal) -> bool:  # noqa: ARG002 (interface)
        """Whether this principal has a credential stored that has run out (no usable access token and nothing to refresh it with), so ``is_linked()`` is False although they did link.

        Lets the catalog tell "linked, but the link expired" from "never
        linked". Default False; a provider that keeps an expired credential
        (oauth21-direct) overrides it.
        """
        return False

    def requires_interactive_session(self, principal: Principal) -> bool:  # noqa: ARG002 (interface)
        """Whether this provider can neither check nor mint *principal*'s credential, because it needs an interactive sign-in session's token that *principal* lacks.

        Callers check this before ``is_linked()`` and tell the caller the
        link cannot be checked with their credential, instead of "not
        linked". Default False; ``OIDCProvider`` returns True for a PAT
        principal (issue #601).
        """
        return False

    @abstractmethod
    async def issue(
        self,
        principal: Principal,
        target: str,
        min_remaining_seconds: int = 300,
        passphrase: SecretBytes | None = None,
    ) -> IssuedCredential:
        """Return a usable credential or raise NeedsUnlockError / well-typed errors.

        Implementations must:
        - Check the cache before hitting any external service.
        - NEVER log or persist passphrases, private keys, or refresh tokens.
        """

    async def revoke(self, principal: Principal, target: str) -> None:  # noqa: B027
        """Revoke / purge a cached credential.  Default is a no-op.

        X509Provider overrides this to zero-overwrite the proxy file before
        unlinking it, then removes the cache entry.
        """

    async def mark_rejected(self, principal: Principal, access_token: str) -> None:  # noqa: B027
        """Record that a backend answered HTTP 401 to *access_token*.  Default is a no-op.

        Called by the aggregator for an injected bearer credential (issue
        #344). OAuth21Provider overrides this so a rejected token stops
        reading as linked until the user re-links; it must never re-link on
        the user's behalf.
        """


class CredentialRegistry:
    """Maps target names to providers.

    Loaded at startup from ``services.yaml`` (via ``Settings.services_file``).
    Targets are registered explicitly; an unknown target raises ``KeyError``
    rather than falling through silently — fail-closed is the right default for
    a credential broker.
    """

    def __init__(self) -> None:
        # target -> provider, populated by register()
        self._target_map: dict[str, CredentialProvider] = {}
        self._log = structlog.get_logger(__name__).bind(component="CredentialRegistry")

    def register(self, target: str, provider: CredentialProvider) -> None:
        """Explicitly bind *target* to *provider*.

        Call this from the startup routine after reading ``services.yaml``.
        """
        if target in self._target_map:
            existing = self._target_map[target]
            self._log.warning(
                "credential_registry.overwrite",
                target=target,
                old_provider=type(existing).__name__,
                new_provider=type(provider).__name__,
            )
        self._target_map[target] = provider
        self._log.info(
            "credential_registry.registered",
            target=target,
            provider=type(provider).__name__,
            cred_class=provider.cred_class,
            execution_model=provider.execution_model,
        )

    async def resolve(self, target: str) -> CredentialProvider:
        """Return the provider bound to *target*, or raise ``KeyError``."""
        if target in self._target_map:
            return self._target_map[target]
        raise KeyError(
            f"No credential provider registered for target {target!r}. "
            "Check services.yaml or call CredentialRegistry.register()."
        )

    async def issue(
        self,
        principal: Principal,
        target: str,
        **kwargs,
    ) -> IssuedCredential:
        """Resolve the provider for *target* and call its issue(), as a convenience."""
        provider = await self.resolve(target)
        self._log.debug(
            "credential_registry.issuing",
            target=target,
            uid=principal.uid,
            provider=type(provider).__name__,
        )
        return await provider.issue(principal, target, **kwargs)
