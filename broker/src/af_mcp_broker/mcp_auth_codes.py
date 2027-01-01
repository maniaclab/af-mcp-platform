"""Self-contained, single-use authorization codes and consent tickets for the MCP OAuth bootstrap flow (issues #140, #374).

The broker acts as an authorization server to MCP clients (``api/mcp_oauth.py``):
after the user approves the client on the portal's consent page, the broker
mints a short-lived opaque code and the browser returns to the MCP client with
it, exactly like any OAuth 2.1 authorization-code response. The MCP client then
redeems that code at ``/v1/oauth/token`` for a PAT.

Broker replicas share no session store and no affinity ties the client's
redemption POST to the replica that issued the code, so the code carries its
own record: it is an AEAD-encrypted (Fernet) token under the same
``BROKER_STATE_KEY`` cipher that carries the consent ticket
(``oauth_state.py``). Any replica can open it; the client sees only opaque
bytes; a tampered or foreign code fails authentication.

What encryption cannot give is single use: a self-contained code is valid on
every replica until it expires. Each code embeds a random id, and redemption
first bumps a ``shared_state`` window counter keyed by that id (``mcp_auth_code:
<id>``) whose TTL is the code's remaining lifetime. Count 1 is the first
presentation; anything higher is a replay. The TTL retires the marker, so
nothing sweeps. This is why the PAT is minted at ``/v1/oauth/token`` (on
redemption) rather than at consent (on issuance): the code, not the
credential, is what a browser history or referrer header could otherwise
leak.

The consent ticket (``ConsentTicketStore``) is single use the same way, keyed
``mcp_consent_ticket:<ticket_id>``: one approve or deny per authorization
request.

If the shared store cannot be reached, redemption is refused
(``SharedStateUnavailableError`` propagates). Unlike the unlock limiter there
is no per-replica fallback: a fallback would let a replayed code through on a
second replica, and RFC 6749 §4.1.2 requires authorization codes to be single
use. The client simply restarts the flow. Consent tickets fail closed for the
same reason: a replayed ticket would mint a second code.
"""

from __future__ import annotations

import math
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from af_mcp_broker.oauth_state import (
    CONSENT_TICKET_TTL_SECONDS,
    ConsentTicket,
    StateTokenError,
    build_consent_ticket,
    decrypt_claims,
    decrypt_consent_ticket,
    encrypt_claims,
)
from af_mcp_broker.shared_state import FallbackSharedState

if TYPE_CHECKING:
    from collections.abc import Callable

    from cryptography.fernet import Fernet

    from af_mcp_broker.shared_state import SharedState

# End-to-end lifetime: browser redirect from the consent page to the MCP
# client, plus that client's follow-up POST to /v1/oauth/token. Generous
# relative to the actual round trip, matching STATE_TOKEN_TTL_SECONDS's own
# "TTL, not a tight deadline" philosophy (oauth_state.py). Also the upper
# bound on a single-use marker's TTL.
_CODE_TTL_SECONDS = 120

# 128-bit random code id, the same size as the state nonce. It only has to be
# unguessable-enough to never collide and to key the single-use marker; the
# code's secrecy comes from the encryption around it.
_CODE_ID_BYTES = 16

# Namespace for single-use markers in the shared store.
_MARKER_KEY_PREFIX = "mcp_auth_code:"
_TICKET_MARKER_KEY_PREFIX = "mcp_consent_ticket:"

# /v1/oauth/authorize requests admitted per client_id host per window, before
# the client's metadata document is fetched. Counted per host, not per
# client_id, so one host cannot multiply its budget with many paths.
_AUTHORIZE_LIMIT = 60
_AUTHORIZE_WINDOW_SECONDS = 60
_AUTHORIZE_KEY_PREFIX = "mcp_oauth_authorize:"

_CODE_FIELDS = (
    "iss",
    "aud",
    "code_id",
    "principal_id",
    "client_id",
    "redirect_uri",
    "code_challenge",
    "client_name",
    "permissions",
    "expires_in_days",
    "token_name",
    "token_note",
    "iat",
    "exp",
)


@dataclass(frozen=True)
class McpAuthCodeRecord:
    """Everything ``/v1/oauth/token`` needs to redeem a code minted at consent."""

    principal_id: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    # None when the MCP client's CIMD document had no client_name -- see
    # cimd_client.CimdClient's docstring for the same convention.
    client_name: str | None
    # The grant and lifetime the user approved; the PAT minted on redemption
    # is a permission PAT with exactly these.
    permissions: frozenset[str]
    expires_in_days: int
    # The PAT's name and note as the user entered them on the consent screen;
    # None when left blank, and the mint then uses its own defaults (see
    # TokenService.mint_for_client).
    token_name: str | None
    token_note: str | None


async def _claim_once(
    shared_state: SharedState, key: str, *, exp: int, ttl_seconds: int, now: int
) -> bool:
    """Bump the single-use marker *key*; True only for its first presentation.

    The marker lives for the token's remaining whole seconds (at least one,
    at most *ttl_seconds*), so a replay inside the token's validity always
    sees a count above one. Raises ``SharedStateUnavailableError`` when the
    store cannot be reached.
    """
    remaining = min(ttl_seconds, max(1, math.ceil(exp - now)))
    window = await shared_state.incr_window(key, remaining)
    return window.count == 1


class McpAuthCodeStore:
    """Issues and redeems self-contained MCP bootstrap authorization codes.

    *clock* returns seconds since the epoch; it is injectable so expiry can
    be tested without sleeping. *issuer* binds codes to this deployment, the
    same way state tokens are bound.
    """

    def __init__(
        self,
        cipher: Fernet,
        shared_state: SharedState,
        *,
        issuer: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._cipher = cipher
        self._shared_state = shared_state
        self._issuer = issuer
        self._clock = clock

    def put(self, record: McpAuthCodeRecord) -> str:
        """Return a fresh opaque code carrying *record*, valid for ``_CODE_TTL_SECONDS``."""
        return encrypt_claims(
            self._cipher,
            {
                "code_id": secrets.token_urlsafe(_CODE_ID_BYTES),
                "principal_id": record.principal_id,
                "client_id": record.client_id,
                "redirect_uri": record.redirect_uri,
                "code_challenge": record.code_challenge,
                # "" (never None -- the payload round-trips through JSON).
                "client_name": record.client_name or "",
                # Sorted list (JSON has no set).
                "permissions": sorted(record.permissions),
                "expires_in_days": record.expires_in_days,
                # "" for None, as client_name.
                "token_name": record.token_name or "",
                "token_note": record.token_note or "",
            },
            iss=self._issuer,
            ttl_seconds=_CODE_TTL_SECONDS,
            now=int(self._clock()),
        )

    async def consume(self, code: str) -> McpAuthCodeRecord | None:
        """Return the record for *code*, or None if forged/expired/already used.

        A code that does not authenticate, has expired, or is not for this
        deployment is None without touching the store, so garbage cannot
        write markers. Raises ``SharedStateUnavailableError`` when the store
        cannot be reached: the caller must refuse redemption (see the module
        docstring). The code is not consumed in that case, so a retry after
        the store recovers still works.
        """
        now = int(self._clock())
        try:
            claims = decrypt_claims(
                self._cipher,
                code,
                fields=_CODE_FIELDS,
                expected_iss=self._issuer,
                ttl_seconds=_CODE_TTL_SECONDS,
                now=now,
            )
        except StateTokenError:
            return None

        if not await _claim_once(
            self._shared_state,
            _MARKER_KEY_PREFIX + str(claims["code_id"]),
            exp=claims["exp"],
            ttl_seconds=_CODE_TTL_SECONDS,
            now=now,
        ):
            return None

        return McpAuthCodeRecord(
            principal_id=claims["principal_id"],
            client_id=claims["client_id"],
            redirect_uri=claims["redirect_uri"],
            code_challenge=claims["code_challenge"],
            client_name=claims["client_name"] or None,
            permissions=frozenset(claims["permissions"]),
            expires_in_days=int(claims["expires_in_days"]),
            token_name=claims["token_name"] or None,
            token_note=claims["token_note"] or None,
        )


class ConsentTicketStore:
    """Issues, opens and consumes single-use consent tickets (``oauth_state.ConsentTicket``), and limits how often a client host may ask for one.

    Same *cipher*, *shared_state*, *issuer* and *clock* roles as
    ``McpAuthCodeStore``. Single use fails closed when the store is down;
    the per-host limit (``admit``) is a soft anti-abuse count and degrades to
    a per-replica count instead.
    """

    def __init__(
        self,
        cipher: Fernet,
        shared_state: SharedState,
        *,
        issuer: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._cipher = cipher
        self._shared_state = shared_state
        self._limits = FallbackSharedState(
            shared_state,
            component="mcp_oauth",
            effect="the /v1/oauth/authorize per-host limit is per-replica "
            "until the store recovers",
        )
        self._issuer = issuer
        self._clock = clock

    async def admit(self, client_id_host: str) -> int | None:
        """Count an authorize request from *client_id_host*; return the seconds to wait when it is over the limit, else None."""
        window = await self._limits.incr_window(
            _AUTHORIZE_KEY_PREFIX + client_id_host, _AUTHORIZE_WINDOW_SECONDS
        )
        if window.count > _AUTHORIZE_LIMIT:
            return max(1, math.ceil(window.ttl_seconds))
        return None

    def issue(
        self,
        *,
        client_id: str,
        client_name: str | None,
        redirect_uri: str,
        mcp_state: str,
        code_challenge: str,
    ) -> str:
        """Return a fresh opaque ticket for a validated MCP authorization request."""
        return build_consent_ticket(
            self._cipher,
            iss=self._issuer,
            client_id=client_id,
            client_name=client_name,
            redirect_uri=redirect_uri,
            mcp_state=mcp_state,
            code_challenge=code_challenge,
            now=int(self._clock()),
        )

    def open(self, token: str) -> ConsentTicket:
        """Decrypt *token*; raises ``StateTokenError`` when it is invalid, expired or foreign."""
        return decrypt_consent_ticket(
            self._cipher, token, expected_iss=self._issuer, now=int(self._clock())
        )

    async def is_used(self, ticket: ConsentTicket) -> bool:
        """Return whether *ticket* was already consumed; raises ``SharedStateUnavailableError`` when the store cannot be reached."""
        window = await self._shared_state.get_window(
            _TICKET_MARKER_KEY_PREFIX + ticket.ticket_id
        )
        return window is not None and window.count >= 1

    async def consume(self, ticket: ConsentTicket) -> bool:
        """Mark *ticket* used; True only for its first consumption.

        Raises ``SharedStateUnavailableError`` when the store cannot be
        reached: the caller must refuse, see the module docstring.
        """
        return await _claim_once(
            self._shared_state,
            _TICKET_MARKER_KEY_PREFIX + ticket.ticket_id,
            exp=ticket.exp,
            ttl_seconds=CONSENT_TICKET_TTL_SECONDS,
            now=int(self._clock()),
        )
