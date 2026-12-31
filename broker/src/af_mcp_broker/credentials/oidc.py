from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

import httpx2
import structlog

from af_mcp_broker.credentials.base import (
    CredentialKind,
    CredentialProvider,
    ExecutionModel,
    IssuedCredential,
)
from af_mcp_broker.credentials.errors import (
    CredentialForbiddenError,
    CredentialNotFoundError,
    CredentialReauthRequiredError,
    CredentialSessionRequiredError,
)

if TYPE_CHECKING:
    from pydantic import SecretBytes

    from af_mcp_broker.config import Settings
    from af_mcp_broker.credentials.cache import CredentialCache
    from af_mcp_broker.principal import Principal

log = structlog.get_logger(__name__)

# Targets served by the OIDC provider — config-overridable at construction time
_DEFAULT_OIDC_TARGETS: frozenset[str] = frozenset({"rucio", "opendata", "af-internal"})

# is_linked() probes Keycloak's stored-brokered-token endpoint, which is a
# real network round-trip; cache the result per subject for this many seconds so
# a burst of calls for the same user (e.g. the aggregator checking several
# tool calls in quick succession) costs one Keycloak request rather than one
# per call. 60s is a defensible middle ground: short enough that a user who
# just completed the linking flow sees it reflected almost immediately, long
# enough to absorb realistic call bursts without hammering Keycloak.
_LINK_CACHE_TTL_SECONDS = 60


@dataclass(frozen=True)
class OIDCLinkStatus:
    """Result of probing Keycloak's stored-brokered-token endpoint.

    ``linked`` is True only on a 200 (Keycloak holds a stored token).
    ``permission_denied`` is True only on a 403 — the caller's own bearer
    token lacks the `read-token` client role Keycloak's ``broker`` requires
    for ``GET /broker/{alias}/token`` (see docs/auth.md's "Required Keycloak
    role" section) — distinct from every other non-200 outcome (no link
    yet, session expired, Keycloak unreachable), all of which are simply
    "not linked". A user can complete the IdP linking flow successfully and
    still get a 403 here if they lack the role, so this lets callers tell
    them why instead of showing an indistinguishable "not linked".

    ``session_required`` is True only for a PAT principal: the endpoint
    accepts only the caller's own Keycloak session token, so the broker
    sends nothing and the link is unknown, not absent (issue #601).
    """

    linked: bool
    permission_denied: bool
    session_required: bool = False


@dataclass
class _LinkStatus:
    status: OIDCLinkStatus
    checked_at: float  # time.monotonic()


class OIDCProvider(CredentialProvider):
    """Issues delegated OIDC bearer tokens by retrieving the user's brokered IAM token from Keycloak.

    Auth flow:
      1. User authenticates to Keycloak (realm: *connect*) and receives a
         Keycloak access token — this is ``principal.raw_token``.
      2. Keycloak has an identity provider link to the configured ``alias``;
         it stores the brokered IAM token internally.
      3. We call the Keycloak stored-brokered-token endpoint:
           GET {OIDC_ISSUER}/broker/{alias}/token
           Authorization: Bearer {principal.raw_token}
         to retrieve the user's current ATLAS IAM access token.
      4. That IAM token is what downstream services (rucio-mcp, etc.) expect.
         Rucio itself performs the RFC 8693 ``aud=rucio`` token exchange
         independently — we hand it the IAM token and it handles the rest.

    Credentials never transit to the LLM/client; they are injected
    server-side by the broker.
    """

    cred_class: ClassVar[str] = "oidc_native"
    execution_model: ClassVar[ExecutionModel] = ExecutionModel.DELEGATED

    def __init__(
        self,
        settings: Settings,
        cache: CredentialCache,
        alias: str,
        targets: frozenset[str] = _DEFAULT_OIDC_TARGETS,
        *,
        http_client: httpx2.AsyncClient,
    ) -> None:
        self._settings = settings
        self._http_client = http_client
        self._cache = cache
        self._alias = alias
        self._targets = targets
        self._link_cache: dict[str, _LinkStatus] = {}
        self._log = structlog.get_logger(__name__).bind(
            provider="OIDCProvider", alias=alias
        )

    async def is_linked(self, principal: Principal) -> bool:
        """Return True if Keycloak holds a brokered ATLAS IAM token for *principal*.

        See ``link_status()`` for the full probe semantics; this is the
        plain-bool view other callers (the credential-issuing pre-check,
        the MCP catalog/aggregator) use when they don't need to distinguish
        *why* a principal isn't linked.
        """
        return (await self.link_status(principal)).linked

    def requires_interactive_session(self, principal: Principal) -> bool:
        """Return True for a PAT principal: Keycloak's brokered-token endpoint accepts only the caller's own Keycloak session token, which a PAT caller does not carry."""
        return principal.authenticated_by_pat

    async def link_status(self, principal: Principal) -> OIDCLinkStatus:
        """Probe Keycloak's stored-brokered-token endpoint for *principal*.

        ``GET {oidc_backchannel_url}/broker/{alias}/token`` with the
        principal's own bearer token: HTTP 200 means Keycloak has a stored
        brokered token (the user completed IdP linking); HTTP 403 means the
        caller's own token lacks the `read-token` client role Keycloak
        requires for this endpoint (see ``OIDCLinkStatus``); any other
        outcome — a different 4xx/5xx response or an unreachable Keycloak —
        is treated as "not linked", since a credential broker should fail
        closed rather than assume linkage it cannot verify. Results are
        cached per subject for ``_LINK_CACHE_TTL_SECONDS`` seconds (see
        module docstring comment). Keyed by ``principal.subject``, not
        ``principal.uid`` -- OIDCProvider has no genuine need for a POSIX
        identity (issue #148), and uid may not exist for its caller at all;
        subject is always present.

        A PAT principal gets ``session_required`` without any request and
        without touching the cache: its ``raw_token`` is the PAT, which
        Keycloak cannot accept and must never receive, and the cache entry
        for the same subject belongs to their JWT sessions (issue #601).
        """
        if self.requires_interactive_session(principal):
            self._log.debug(
                "oidc.is_linked.session_required",
                subject=principal.subject,
                token_id=principal.token_id,
            )
            return OIDCLinkStatus(
                linked=False, permission_denied=False, session_required=True
            )

        now = time.monotonic()
        cached = self._link_cache.get(principal.subject)
        if cached is not None and (now - cached.checked_at) <= _LINK_CACHE_TTL_SECONDS:
            return cached.status

        status = await self._probe_linked(principal)
        self._link_cache[principal.subject] = _LinkStatus(status=status, checked_at=now)
        return status

    async def _probe_linked(self, principal: Principal) -> OIDCLinkStatus:
        broker_token_url = f"{self._settings.oidc_backchannel_url.rstrip('/')}/broker/{self._alias}/token"
        headers = {"Authorization": f"Bearer {principal.raw_token.get_secret_value()}"}
        try:
            resp = await self._http_client.head(
                broker_token_url, headers=headers, timeout=10.0
            )
            if resp.status_code == 405:
                # Some Keycloak versions don't allow HEAD on this endpoint —
                # fall back to a minimal GET and discard the body.
                resp = await self._http_client.get(
                    broker_token_url, headers=headers, timeout=10.0
                )
        except httpx2.HTTPError as exc:
            self._log.warning(
                "oidc.is_linked.probe_failed", uid=principal.uid, error=str(exc)
            )
            return OIDCLinkStatus(linked=False, permission_denied=False)
        if resp.status_code == 403:
            self._log.warning("oidc.is_linked.permission_denied", uid=principal.uid)
            return OIDCLinkStatus(linked=False, permission_denied=True)
        return OIDCLinkStatus(linked=resp.status_code == 200, permission_denied=False)

    async def issue(
        self,
        principal: Principal,
        target: str,
        min_remaining_seconds: int = 300,
        passphrase: SecretBytes | None = None,  # noqa: ARG002 (interface)
    ) -> IssuedCredential:
        """Return a bearer credential carrying the user's ATLAS IAM token.

        Callers are expected to have gated on ``is_linked()`` already (see
        ``api/credentials.py``); this method assumes linkage and only handles
        the narrower failure modes of the fetch itself.

        Raises:
            CredentialReauthRequiredError: if the Keycloak brokered-token endpoint
                rejects the principal's token (session expired — user must re-link).
            CredentialNotFoundError: if no brokered token is stored yet (user must
                link their ATLAS account from the portal's Identities page).
            CredentialSessionRequiredError: if *principal* authenticated with a
                PAT (see ``requires_interactive_session``).

        """
        self._log.debug(
            "oidc.issue.start",
            subject=principal.subject,
            target=target,
        )

        # Refused before the cache read, not only before the fetch: the
        # cache is keyed by (subject, target), so it may hold the IAM token
        # a JWT session of the same user minted, and a PAT call would
        # otherwise succeed or fail depending on that (issue #601).
        if self.requires_interactive_session(principal):
            self._log.info(
                "oidc.issue.session_required",
                subject=principal.subject,
                target=target,
                token_id=principal.token_id,
            )
            raise CredentialSessionRequiredError

        # Cache hit — avoid a round-trip to Keycloak
        cached = await self._cache.get(
            principal.subject, target, min_remaining=min_remaining_seconds
        )
        if cached is not None:
            self._log.debug(
                "oidc.issue.cache_hit", subject=principal.subject, target=target
            )
            return cached

        async def _do_fetch() -> IssuedCredential:
            iam_token, expires_at = await self._fetch_brokered_token(principal)

            audit_id = uuid.uuid4().hex
            cred = IssuedCredential(
                cred_class=self.cred_class,
                target=target,
                kind=CredentialKind.BEARER,
                expires_at=expires_at,
                payload={
                    "access_token": iam_token,
                    "token_type": "Bearer",
                },
                audit_id=audit_id,
                source="keycloak_brokered_token",
                execution_model=self.execution_model,
            )

            await self._cache.put(
                principal.subject, target, cred, expires_at=expires_at
            )
            self._log.info(
                "oidc.issue.success",
                subject=principal.subject,
                target=target,
                audit_id=audit_id,
                expires_at=expires_at,
            )
            return cred

        # Single-flighted: concurrent misses for this (subject, target) await
        # one brokered-token fetch instead of each independently hitting
        # Keycloak (issue #94).
        return await self._cache.get_or_mint(
            principal.subject, target, min_remaining_seconds, _do_fetch
        )

    async def _fetch_brokered_token(self, principal: Principal) -> tuple[str, float]:
        """Call Keycloak's stored-brokered-token endpoint.

        Returns ``(iam_access_token, expires_at_epoch)``.

        Raises a ``CredentialError`` on 401 (session expired), 403 (caller's token
        lacks the `read-token` client role — see ``OIDCLinkStatus``), and
        404 (no stored token — user must re-link).
        """
        broker_token_url = f"{self._settings.oidc_backchannel_url.rstrip('/')}/broker/{self._alias}/token"

        resp = await self._http_client.get(
            broker_token_url,
            headers={
                "Authorization": f"Bearer {principal.raw_token.get_secret_value()}"
            },
            timeout=10.0,
        )

        if resp.status_code == 401:
            raise CredentialReauthRequiredError(
                detail=(
                    "Your Keycloak session has expired or the ATLAS IAM "
                    "identity link is invalid. Please re-authenticate and "
                    "reconnect your ATLAS account from the portal's "
                    "Identities page."
                ),
            )
        if resp.status_code == 403:
            raise CredentialForbiddenError(
                detail=(
                    "Your account isn't authorized to retrieve a stored "
                    f"ATLAS IAM token. Contact {self._settings.support_contact} "
                    "to be granted access, then link (or re-link) your ATLAS "
                    "account from the portal's Identities page."
                ),
            )
        if resp.status_code == 404:
            raise CredentialNotFoundError(
                detail=(
                    "No ATLAS IAM token stored for your account. "
                    "Link your ATLAS account from the portal's Identities page."
                ),
            )

        resp.raise_for_status()
        data = resp.json()

        iam_access_token: str = data["access_token"]
        # Keycloak returns expires_in (relative seconds); compute absolute epoch
        expires_in: int = int(data.get("expires_in", 300))
        expires_at: float = time.time() + expires_in

        return iam_access_token, expires_at
