"""Stateless, AEAD-encrypted OAuth 2.1 flow state.

See issue #66's "State token design" section for the full rationale. The
``state`` parameter round-tripped between ``/v1/oauth/authorize/{alias}`` and
``/v1/oauth/callback/{alias}`` carries everything the callback needs to
resume the flow (PKCE verifier, return URL, initiating subject) without any
server-side session storage — broker replicas share no session store.

Because the PKCE verifier travels inside it, the token uses authenticated
*encryption* (Fernet — AES-128-CBC + HMAC-SHA256), not just a signature: a
signed-only token would leak the verifier to anyone with access to logs,
browser history, or a reverse proxy.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from cryptography.fernet import InvalidToken

from af_mcp_broker.errors import BrokerError

if TYPE_CHECKING:
    from cryptography.fernet import Fernet

# TTL for the encrypted state token, in seconds — also embedded as `exp`
# inside the payload so validation is belt-and-braces even though Fernet's
# own `ttl=` argument already rejects tokens minted more than this long ago.
STATE_TOKEN_TTL_SECONDS = 300

# Raw byte length of the nonce embedded in the state token and mirrored in
# the browser cookie (128 bits, per issue #66's state token design).
_NONCE_BYTES = 16

# Cookie carrying the nonce back to the callback; scoped narrowly to the
# callback path so it is never sent on unrelated /v1 requests.
NONCE_COOKIE_NAME = "oauth_state_nonce"
NONCE_COOKIE_PATH = "/v1/oauth/callback/"

_STATE_PAYLOAD_FIELDS = (
    "iss",
    "aud",
    "sub",
    "alias",
    "pkce_verifier",
    "return_url",
    "nonce",
    "iat",
    "exp",
)


class StateTokenError(BrokerError):
    """Raised for any invalid, expired, malformed, or mis-audienced state token."""


def encrypt_claims(
    cipher: Fernet,
    claims: dict[str, Any],
    *,
    iss: str,
    ttl_seconds: int,
    now: int | None = None,
) -> str:
    """Encrypt *claims* plus ``iss``/``aud``/``iat``/``exp`` into an opaque Fernet token.

    *now* (whole seconds since the epoch) exists so a caller can inject a
    clock; it defaults to the wall clock.
    """
    issued_at = int(time.time()) if now is None else now
    payload = {
        "iss": iss,
        "aud": iss,
        **claims,
        "iat": issued_at,
        "exp": issued_at + ttl_seconds,
    }
    return cipher.encrypt_at_time(json.dumps(payload).encode(), issued_at).decode()


def decrypt_claims(
    cipher: Fernet,
    token: str,
    *,
    fields: tuple[str, ...],
    expected_iss: str,
    ttl_seconds: int,
    now: int | None = None,
) -> dict[str, Any]:
    """Decrypt a token minted by ``encrypt_claims`` and return its payload.

    Raises ``StateTokenError`` on any failure: Fernet TTL/HMAC failure,
    malformed JSON, a payload missing any of *fields*, an ``iss``/``aud`` that
    does not match *expected_iss* (rejects tokens minted for another
    deployment), or an already-past ``exp`` (belt-and-braces on top of
    Fernet's own ``ttl=`` enforcement).
    """
    current = int(time.time()) if now is None else now
    try:
        raw = cipher.decrypt_at_time(token.encode(), ttl_seconds, current)
    except (InvalidToken, UnicodeEncodeError) as exc:
        raise StateTokenError("state token is invalid or expired") from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StateTokenError("state token payload is not valid JSON") from exc

    if not isinstance(data, dict):
        raise StateTokenError("state token payload is not a JSON object")

    missing = [k for k in fields if k not in data]
    if missing:
        raise StateTokenError(f"state token missing fields: {', '.join(missing)}")

    if data["iss"] != expected_iss or data["aud"] != expected_iss:
        raise StateTokenError("state token iss/aud does not match this deployment")

    if data["exp"] <= current:
        raise StateTokenError("state token has expired")

    return data


@dataclass(frozen=True)
class StatePayload:
    iss: str
    aud: str
    sub: str
    alias: str
    pkce_verifier: str
    return_url: str
    nonce: str
    iat: int
    exp: int


def generate_nonce() -> str:
    """Return a fresh 128-bit random nonce, base64url-encoded (no padding).

    Padding is stripped so the value is safe to use unquoted as a cookie
    value -- ``=`` is technically legal in a cookie-octet, but some cookie
    codecs (including Python's stdlib ``http.cookies``) quote values that
    contain it, and quoting round-trips inconsistently across HTTP clients.
    """
    return (
        base64.urlsafe_b64encode(secrets.token_bytes(_NONCE_BYTES)).decode().rstrip("=")
    )


def generate_pkce_pair() -> tuple[str, str]:
    """Return ``(code_verifier, code_challenge)`` for PKCE S256 (RFC 7636).

    ``code_verifier`` is 32 random bytes, base64url-encoded without padding
    (43 characters — the RFC's recommended length, within the 43-128 char
    range of unreserved characters it requires).
    """
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


# A relative path starting with exactly one '/' (rejects absolute URLs,
# scheme-relative '//host' URLs, and anything not starting with '/').
_RETURN_URL_RE = re.compile(r"^/(?!/)[^\r\n]*$")


def sanitize_return_url(return_url: str | None) -> str:
    """Validate *return_url* is a safe same-origin relative path.

    Only relative paths starting with a single ``/`` are allowed — no
    scheme, no host, no leading ``//`` (which browsers treat as
    protocol-relative and would silently redirect off-site), and no ``..``
    path-traversal segments. Returns ``"/"`` when *return_url* is None.
    Raises ``ValueError`` for anything else, so callers can turn it into a
    400.
    """
    if return_url is None:
        return "/"
    if not _RETURN_URL_RE.match(return_url):
        msg = f"return_url must be a relative path starting with '/': {return_url!r}"
        raise ValueError(msg)
    path_only = return_url.split("?", 1)[0].split("#", 1)[0]
    if ".." in path_only.split("/"):
        msg = f"return_url must not contain '..' path segments: {return_url!r}"
        raise ValueError(msg)
    return return_url


def append_linked_query_param(return_url: str, alias: str) -> str:
    """Append ``linked=<alias>`` to *return_url*'s query string.

    Lets the OAuth 2.1 callback tell the portal which provider was just
    linked, so the Identities page can show a confirmation banner without an
    extra round trip. Preserves any existing query string rather than
    clobbering it — a plain ``f"{return_url}?linked={alias}"`` would double
    up on ``?`` if *return_url* already has query parameters.
    """
    parsed = urlparse(return_url)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    query.append(("linked", alias))
    return urlunparse(parsed._replace(query=urlencode(query)))


def append_linked_error_params(
    return_url: str,
    alias: str,
    error: str,
    *,
    error_description: str | None = None,
    error_uri: str | None = None,
) -> str:
    """Append OAuth 2.1 error params to *return_url*'s query string.

    Sibling to ``append_linked_query_param`` for the failure path (per OAuth
    2.1 §4.1.2.1, a backend AS's callback redirect carries either ``code`` or
    ``error`` -- never both). Lets the OAuth 2.1 callback tell the portal
    which provider failed to link and why, so the Identities page can show an
    error banner instead of a bare validation error. ``linked_error_alias``
    is included (unlike the success path's bare ``linked=<alias>``, which
    doubles as both the alias and the banner trigger) so the portal can look
    up the failed provider's ``display_name`` the same way the success path
    does. ``error_description``/``error_uri`` are omitted from the query
    string entirely when absent, rather than appended as empty strings.
    """
    parsed = urlparse(return_url)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    query.append(("linked_error_alias", alias))
    query.append(("linked_error", error))
    if error_description is not None:
        query.append(("linked_error_description", error_description))
    if error_uri is not None:
        query.append(("linked_error_uri", error_uri))
    return urlunparse(parsed._replace(query=urlencode(query)))


def build_state_token(
    cipher: Fernet,
    *,
    iss: str,
    sub: str,
    alias: str,
    pkce_verifier: str,
    return_url: str,
    nonce: str,
) -> str:
    """Encrypt an OAuth flow's in-flight state into an opaque token."""
    return encrypt_claims(
        cipher,
        {
            "sub": sub,
            "alias": alias,
            "pkce_verifier": pkce_verifier,
            "return_url": return_url,
            "nonce": nonce,
        },
        iss=iss,
        ttl_seconds=STATE_TOKEN_TTL_SECONDS,
    )


def decrypt_state_token(
    cipher: Fernet, token: str, *, expected_iss: str
) -> StatePayload:
    """Decrypt and validate a state token minted by ``build_state_token``.

    Raises ``StateTokenError`` on any failure: Fernet TTL/HMAC failure,
    malformed JSON, missing fields, an ``iss``/``aud`` that does not match
    *expected_iss* (rejects tokens minted for another deployment), or an
    already-past ``exp`` (belt-and-braces on top of Fernet's own ``ttl=``
    enforcement).
    """
    data = decrypt_claims(
        cipher,
        token,
        fields=_STATE_PAYLOAD_FIELDS,
        expected_iss=expected_iss,
        ttl_seconds=STATE_TOKEN_TTL_SECONDS,
    )
    return StatePayload(**{k: data[k] for k in _STATE_PAYLOAD_FIELDS})


# ---------------------------------------------------------------------------
# MCP OAuth consent ticket (api/mcp_oauth.py) -- carries a validated MCP
# authorization request from /v1/oauth/authorize, through the portal's
# consent page, to POST /v1/oauth/consent. Same cipher and iss/aud binding as
# the state token above, but no user: at authorize time nobody has
# authenticated, and the user is bound only when they approve, by their JWT.
# Single use is enforced by mcp_auth_codes.ConsentTicketStore.
# ---------------------------------------------------------------------------

# Long enough for a portal login plus reading the consent screen.
CONSENT_TICKET_TTL_SECONDS = 600

# 128-bit random ticket id; keys the single-use marker.
_TICKET_ID_BYTES = 16

_CONSENT_TICKET_FIELDS = (
    "iss",
    "aud",
    "ticket_id",
    "client_id",
    "client_name",
    "redirect_uri",
    "mcp_state",
    "code_challenge",
    "iat",
    "exp",
)


@dataclass(frozen=True)
class ConsentTicket:
    ticket_id: str
    # The MCP client's CIMD URL, validated at authorize time.
    client_id: str
    # The name the client's CIMD document declares; None when it has none.
    client_name: str | None
    # Validated against the client's CIMD document at authorize time.
    redirect_uri: str
    # The MCP client's own ``state``, echoed back on the redirect.
    mcp_state: str
    # The MCP client's PKCE S256 challenge for its /v1/oauth/token call.
    code_challenge: str
    iat: int
    exp: int


def build_consent_ticket(
    cipher: Fernet,
    *,
    iss: str,
    client_id: str,
    client_name: str | None,
    redirect_uri: str,
    mcp_state: str,
    code_challenge: str,
    now: int | None = None,
) -> str:
    """Encrypt a validated MCP authorization request into an opaque consent ticket, valid for ``CONSENT_TICKET_TTL_SECONDS``."""
    return encrypt_claims(
        cipher,
        {
            "ticket_id": secrets.token_urlsafe(_TICKET_ID_BYTES),
            "client_id": client_id,
            # "" (never None -- the payload round-trips through JSON).
            "client_name": client_name or "",
            "redirect_uri": redirect_uri,
            "mcp_state": mcp_state,
            "code_challenge": code_challenge,
        },
        iss=iss,
        ttl_seconds=CONSENT_TICKET_TTL_SECONDS,
        now=now,
    )


def decrypt_consent_ticket(
    cipher: Fernet, token: str, *, expected_iss: str, now: int | None = None
) -> ConsentTicket:
    """Decrypt and validate a ticket minted by ``build_consent_ticket``.

    Same failure modes as ``decrypt_state_token``: any invalid, expired,
    malformed or foreign ticket raises ``StateTokenError``. Whether the
    ticket was already used is not checked here.
    """
    data = decrypt_claims(
        cipher,
        token,
        fields=_CONSENT_TICKET_FIELDS,
        expected_iss=expected_iss,
        ttl_seconds=CONSENT_TICKET_TTL_SECONDS,
        now=now,
    )
    return ConsentTicket(
        ticket_id=data["ticket_id"],
        client_id=data["client_id"],
        client_name=data["client_name"] or None,
        redirect_uri=data["redirect_uri"],
        mcp_state=data["mcp_state"],
        code_challenge=data["code_challenge"],
        iat=data["iat"],
        exp=data["exp"],
    )
