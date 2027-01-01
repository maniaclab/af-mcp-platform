"""The broker as an OAuth-facing authorization server for MCP clients (issue #140).

``/mcp`` accepts a broker-issued PAT (``pat.py``/``pat_auth.py``). The other
way to obtain one is the portal's ``POST /v1/tokens`` -- which requires an
already-authenticated Keycloak session, i.e. a human copy-pasting a token
into a client config. This module is the bootstrap for clients with no
credential: an MCP client can point at ``/v1/oauth/authorize``, send the
user through the portal's consent page, and come back with a working PAT.

The broker is emphatically **not** becoming an identity provider here -- see
issue #144's "the broker is not an authorization server in the identity
sense" resolution. The user authenticates to the portal with Keycloak, and
the consent API is ordinary JWT-authenticated ``/v1``:

    MCP client --/v1/oauth/authorize--> broker
      allowlist, per-host limit, CIMD fetch, redirect_uri, PKCE checks
      broker --302--> portal /authorize/?ticket=<encrypted request>
    portal (Keycloak login) --GET /v1/oauth/consent--> broker
      the screen: who the client is, where it returns, what it may do
    user approves or denies --POST /v1/oauth/consent--> broker
      approve: store the approval, mint an MCP auth code
      <- redirect_url back to the MCP client (code, or access_denied)
    MCP client --code + PKCE verifier--> broker's /v1/oauth/token
      broker mints a permission PAT, returns it as `access_token`

The consent ticket names no user. The user is bound only at
``POST /v1/oauth/consent``, by their JWT, so ``keycloak_dependency``'s
audience check and ``require_platform_member`` apply unchanged, and a
crafted authorize link can never mint a PAT without the user seeing and
approving the client. The ticket is single use
(``mcp_auth_codes.ConsentTicketStore``).

Client registration is CIMD (``cimd_client.py``), mirroring rucio-mcp's
in-house reference implementation: ``client_id`` is an https URL the broker
dereferences at authorize time, self-referential, carrying the client's
``redirect_uris`` -- no ``/register`` endpoint, no per-client database.
``Settings.mcp_oauth_allowed_client_ids`` optionally limits which clients
may start the flow at all.

The PAT minted at ``/token`` is transported in the ``access_token`` field
because that is the shape OAuth clients understand -- see issue #144's
"the returned PAT is not an OAuth access token in the security architecture"
framing. It authorizes nothing on ``/v1`` (still Keycloak-JWT-only); it is
only ever valid on ``/mcp``, exactly like a PAT minted via the portal.
"""

from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import quote, urlencode, urlparse

import jwt
import structlog
from fastapi import (
    APIRouter,
    Depends,
    Form,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict

from af_mcp_broker.api.auth import keycloak_dependency
from af_mcp_broker.api.errors import RateLimitedHTTPException
from af_mcp_broker.broker_state import get_broker_state, get_state_settings
from af_mcp_broker.cimd_client import (
    CimdError,
    is_allowed_client,
    is_loopback_host,
    redirect_uri_matches,
)
from af_mcp_broker.config import (
    Settings,  # noqa: TC001 -- FastAPI resolves the dependency annotations at runtime
)
from af_mcp_broker.mcp_auth_codes import McpAuthCodeRecord
from af_mcp_broker.oauth_state import StateTokenError
from af_mcp_broker.principal import (
    Principal,
)
from af_mcp_broker.retry_after import (
    RateLimiter,
    log_rate_limited,
    retry_at_timestamp,
)
from af_mcp_broker.service_status import PermissionGrant, permission_grants
from af_mcp_broker.shared_state import SharedStateUnavailableError
from af_mcp_broker.tokens import TokenMintRateLimitedError
from af_mcp_broker.tokens.views import (
    ClientAuthorizationsResponse,
    PreviousApproval,
    RevokeClientAuthorizationResponse,
    TokenNameField,
    TokenNoteField,
    client_id_host,
)

if TYPE_CHECKING:
    from af_mcp_broker.mcp_auth_codes import ConsentTicketStore, McpAuthCodeStore
    from af_mcp_broker.oauth_state import ConsentTicket

log = structlog.get_logger(__name__)

# The credential-less bootstrap routes: /oauth/authorize and /oauth/token.
router = APIRouter(tags=["mcp-oauth"])
# The JWT-authenticated consent and connected-apps routes the portal calls.
consent_router = APIRouter(tags=["mcp-oauth"])

# PKCE code_challenge_method this broker accepts from MCP clients -- "plain"
# is deliberately not supported (RFC 7636 §4.2 allows it, but it defeats the
# point of PKCE against an attacker who can observe the authorize request).
_CODE_CHALLENGE_METHOD = "S256"

_NOT_CONFIGURED = "MCP OAuth bootstrap is not configured"


def _oauth_error_redirect(redirect_uri: str, error: str, state: str) -> Response:
    query = urlencode({"error": error, "state": state})
    return RedirectResponse(
        url=f"{redirect_uri}?{query}", status_code=status.HTTP_302_FOUND
    )


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def _auth_code_store(request: Request) -> McpAuthCodeStore:
    store = get_broker_state(request).mcp_auth_code_store
    if store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NOT_CONFIGURED
        )
    return store


def _consent_tickets(request: Request) -> ConsentTicketStore:
    store = get_broker_state(request).consent_ticket_store
    if store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NOT_CONFIGURED
        )
    return store


def _require_allowed_client(client_id: str, settings: Settings) -> None:
    """Refuse *client_id* when the deployment allows only listed clients and it is not one."""
    if not is_allowed_client(client_id, settings.mcp_oauth_allowed_client_ids):
        log.info("mcp_oauth.client_refused", client_id=client_id)
        raise _bad_request("client_id is not allowed on this deployment")


def _b64url_no_pad(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _pkce_challenge_matches(verifier: str, challenge: str) -> bool:
    """Return True if S256(*verifier*) == *challenge* (RFC 7636 §4.6)."""
    return (
        _b64url_no_pad(hashlib.sha256(verifier.encode("ascii")).digest()) == challenge
    )


def _iso_z(epoch: float) -> str:
    """Render *epoch* as a whole-second UTC ISO 8601 time with a ``Z`` suffix."""
    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get(
    "/oauth/authorize",
    summary="Begin the MCP OAuth discovery bootstrap flow",
)
async def authorize(
    request: Request,
    settings: Annotated[Settings, Depends(get_state_settings)],
    response_type: Annotated[str, Query()] = "code",
    client_id: Annotated[str | None, Query()] = None,
    redirect_uri: Annotated[str | None, Query()] = None,
    state: Annotated[str, Query()] = "",
    code_challenge: Annotated[str | None, Query()] = None,
    code_challenge_method: Annotated[str | None, Query()] = None,
) -> Response:
    """Validate the MCP client's authorization request, then send the browser to the portal's consent page.

    No credential is required (or possible) here -- this is the *start* of
    authentication, not a request this broker can already authorize.
    ``client_id``/``redirect_uri`` are validated against the client's CIMD
    document before anything else, since nothing else in this handler may
    safely redirect the browser to an unvalidated URI. Nothing is minted
    here: the consent page decides.
    """
    tickets = _consent_tickets(request)

    if not client_id or not redirect_uri:
        raise _bad_request("client_id and redirect_uri are required")

    _require_allowed_client(client_id, settings)

    retry_after_seconds = await tickets.admit(client_id_host(client_id))
    if retry_after_seconds is not None:
        raise RateLimitedHTTPException(
            "Too many authorization requests for this client host. "
            f"Try again in {retry_after_seconds}s.",
            limiter=RateLimiter.MCP_OAUTH_AUTHORIZE,
            retry_after_seconds=retry_after_seconds,
        )

    try:
        cimd_client = await get_broker_state(request).cimd_resolver.resolve(client_id)
    except CimdError as exc:
        raise _bad_request(f"Invalid client_id: {exc}") from exc

    if not any(
        redirect_uri_matches(redirect_uri, declared)
        for declared in cimd_client.redirect_uris
    ):
        raise _bad_request("redirect_uri is not registered for this client_id")

    # redirect_uri is validated against the client's own CIMD document --
    # every error from here on can be safely reported by redirecting there
    # (OAuth 2.1 §4.1.2.1), rather than as a bare 400.
    if response_type != "code":
        return _oauth_error_redirect(redirect_uri, "unsupported_response_type", state)
    if code_challenge_method != _CODE_CHALLENGE_METHOD or not code_challenge:
        return _oauth_error_redirect(redirect_uri, "invalid_request", state)

    ticket = tickets.issue(
        client_id=client_id,
        client_name=cimd_client.client_name,
        redirect_uri=redirect_uri,
        mcp_state=state,
        code_challenge=code_challenge,
    )
    # PORTAL_URL is the chart's hosts.portal; empty, the path is host-relative
    # (the local-dev portal proxies /v1 to the broker, so both share a host).
    # The trailing slash is the static page's own path: without it the
    # portal's nginx answers with one more redirect to /authorize/.
    portal = settings.portal_url.rstrip("/")
    return RedirectResponse(
        url=f"{portal}/authorize/?ticket={quote(ticket, safe='')}",
        status_code=status.HTTP_302_FOUND,
    )


# ---------------------------------------------------------------------------
# Consent (the portal's /authorize page)
# ---------------------------------------------------------------------------


class ConsentRequestResponse(BaseModel):
    """What the consent screen shows about a pending authorization request."""

    model_config = ConfigDict(frozen=True)

    # The client's identity is its client_id URL and that URL's host;
    # client_name is only what the client says about itself (None when its
    # document has none).
    client_id: str
    client_id_host: str
    client_name: str | None
    # Where the browser goes after a decision: the user should recognise it.
    redirect_uri: str
    redirect_host: str
    redirect_is_loopback: bool
    redirect_host_matches_client: bool
    # Every permission the caller holds, the same shape as GET /v1/permissions.
    available_permissions: list[PermissionGrant]
    # The caller's stored approval of this client, to pre-fill the form.
    previous_approval: PreviousApproval | None
    default_expires_in_days: int
    max_expires_in_days: int
    # The PAT name to pre-fill: the client's own name when none of the
    # caller's live PATs holds it, else None (the mint then generates the
    # dated default, which is not known before the PAT exists).
    default_token_name: str | None
    # When the ticket expires; the decision must be posted before.
    expires_at: str


class ConsentDecisionRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    ticket: str
    decision: Literal["approve", "deny"]
    # Required to approve; ignored for a denial.
    permissions: list[str] | None = None
    expires_in_days: int | None = None
    # The PAT's name and note, constrained as POST /v1/tokens's; optional
    # (blank keeps the defaults) and ignored for a denial.
    name: TokenNameField = None
    note: TokenNoteField = None


class ConsentDecisionResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    # The MCP client's redirect_uri with code and state (approve) or
    # error=access_denied and state (deny); the portal navigates there.
    redirect_url: str


def _open_ticket(tickets: ConsentTicketStore, token: str) -> ConsentTicket:
    try:
        return tickets.open(token)
    except StateTokenError as exc:
        raise _bad_request("consent ticket is invalid or expired") from exc


def _consent_store_unavailable(exc: SharedStateUnavailableError) -> HTTPException:
    # Fail closed: without the shared store a ticket could be used twice.
    log.warning("mcp_oauth.consent_refused_shared_state_unavailable", error=str(exc))
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="The authorization request could not be verified; try again.",
    )


@consent_router.get(
    "/oauth/consent",
    response_model=ConsentRequestResponse,
    summary="Describe a pending MCP client authorization for the consent screen",
)
async def get_consent(
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
    settings: Annotated[Settings, Depends(get_state_settings)],
    ticket: Annotated[str, Query()],
) -> ConsentRequestResponse:
    """Return what the consent screen shows for *ticket*; nothing is decided or consumed."""
    tickets = _consent_tickets(request)
    pending = _open_ticket(tickets, ticket)
    try:
        used = await tickets.is_used(pending)
    except SharedStateUnavailableError as exc:
        raise _consent_store_unavailable(exc) from exc
    if used:
        raise _bad_request("consent ticket was already used")
    _require_allowed_client(pending.client_id, settings)

    state = get_broker_state(request)
    client_host = client_id_host(pending.client_id)
    redirect_host = urlparse(pending.redirect_uri).hostname or ""
    return ConsentRequestResponse(
        client_id=pending.client_id,
        client_id_host=client_host,
        client_name=pending.client_name,
        redirect_uri=pending.redirect_uri,
        redirect_host=redirect_host,
        redirect_is_loopback=is_loopback_host(redirect_host),
        redirect_host_matches_client=redirect_host == client_host,
        available_permissions=permission_grants(
            principal, state.entitlement_policy, state.service_registry
        ),
        previous_approval=await state.tokens.previous_approval(
            principal, pending.client_id
        ),
        default_expires_in_days=settings.pat_default_expiry_days,
        max_expires_in_days=settings.pat_default_expiry_days,
        default_token_name=await state.tokens.consent_token_name(
            principal, pending.client_name
        ),
        expires_at=_iso_z(pending.exp),
    )


@consent_router.post(
    "/oauth/consent",
    response_model=ConsentDecisionResponse,
    summary="Approve or deny a pending MCP client authorization",
)
async def post_consent(
    request: Request,
    body: ConsentDecisionRequest,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
    settings: Annotated[Settings, Depends(get_state_settings)],
) -> ConsentDecisionResponse:
    """Record the caller's decision on *ticket* and return where to send the browser.

    The caller is whoever's JWT this is: the ticket names nobody. An approval
    is validated before the ticket is consumed, so a correctable mistake
    (no permission chosen, one not held, a token name already in use)
    leaves the request open; once consumed, a ticket cannot be decided again.
    """
    tickets = _consent_tickets(request)
    pending = _open_ticket(tickets, body.ticket)
    _require_allowed_client(pending.client_id, settings)
    service = get_broker_state(request).tokens

    grant: frozenset[str] = frozenset()
    expires_in_days = 0
    token_name: str | None = None
    if body.decision == "approve":
        if body.expires_in_days is None:
            raise _bad_request("expires_in_days is required to approve")
        expires_in_days = body.expires_in_days
        grant = service.validate_approval(
            principal, body.permissions or [], expires_in_days
        )
        # Checked here, while the user can still change the name; the mint at
        # /token falls back to the dated default should the name be taken in
        # between.
        token_name = await service.check_client_token_name(principal, body.name)

    try:
        first_use = await tickets.consume(pending)
    except SharedStateUnavailableError as exc:
        raise _consent_store_unavailable(exc) from exc
    if not first_use:
        raise _bad_request("consent ticket was already used")

    if body.decision == "deny":
        log.info(
            "mcp_oauth.consent.denied",
            subject=principal.subject,
            client_id=pending.client_id,
        )
        query = urlencode({"error": "access_denied", "state": pending.mcp_state})
        return ConsentDecisionResponse(redirect_url=f"{pending.redirect_uri}?{query}")

    await service.approve_client(
        principal,
        client_id=pending.client_id,
        client_name=pending.client_name,
        permissions=grant,
        expires_in_days=expires_in_days,
    )
    code = _auth_code_store(request).put(
        McpAuthCodeRecord(
            principal_id=principal.subject,
            client_id=pending.client_id,
            redirect_uri=pending.redirect_uri,
            code_challenge=pending.code_challenge,
            client_name=pending.client_name,
            permissions=grant,
            expires_in_days=expires_in_days,
            token_name=token_name,
            token_note=body.note,
        )
    )
    query = urlencode({"code": code, "state": pending.mcp_state})
    return ConsentDecisionResponse(redirect_url=f"{pending.redirect_uri}?{query}")


@consent_router.get(
    "/oauth/authorizations",
    response_model=ClientAuthorizationsResponse,
    summary="List the MCP clients the caller has approved",
)
async def list_authorizations(
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
) -> ClientAuthorizationsResponse:
    return await get_broker_state(request).tokens.list_client_authorizations(principal)


@consent_router.delete(
    "/oauth/authorizations/{client_id:path}",
    response_model=RevokeClientAuthorizationResponse,
    summary="Revoke an approved MCP client and every PAT minted for it",
)
async def revoke_authorization(
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
    client_id: Annotated[str, Path()],
) -> RevokeClientAuthorizationResponse:
    """Forget the caller's approval of *client_id* (URL-encoded) and revoke its live PATs; 404 when there is none."""
    return await get_broker_state(request).tokens.revoke_client_authorization(
        principal, client_id
    )


_UNVERIFIED_ISS_MAX = 256
_UNVERIFIED_NAME_MAX = 64
_UNVERIFIED_CLAIMS_MAX = 32


def _unverified_assertion_fields(token: str | None) -> dict[str, Any]:
    """Describe an assertion's issuer, header and claim names for the rejection log.

    Diagnoses which issuer an assertion grant comes from (#710). Every value
    is read from a token whose signature, expiry and audience are NOT checked,
    so it is attacker-controlled: it is for the log line only and must never
    feed any decision. Only the issuer, ``typ``, ``alg`` and the claim names
    are returned, truncated; no other claim value and never the token.
    Never raises: an absent or undecodable token yields ``unverified_parse_error``.
    """
    if token is None:
        return {"unverified_parse_error": "missing"}
    try:
        header = jwt.get_unverified_header(token)
        payload = jwt.decode(
            token,
            options={
                "verify_signature": False,
                "verify_exp": False,
                "verify_nbf": False,
                "verify_iat": False,
                "verify_aud": False,
                "verify_iss": False,
            },
        )
    except Exception as exc:  # noqa: BLE001 - diagnostics must never fail the request
        return {"unverified_parse_error": type(exc).__name__}
    fields: dict[str, Any] = {}
    iss = payload.get("iss")
    if isinstance(iss, str):
        fields["unverified_iss"] = iss[:_UNVERIFIED_ISS_MAX]
    for key in ("typ", "alg"):
        value = header.get(key)
        if isinstance(value, str):
            fields[f"unverified_{key}"] = value[:_UNVERIFIED_NAME_MAX]
    fields["unverified_claims"] = [
        name[:_UNVERIFIED_NAME_MAX] for name in sorted(payload)[:_UNVERIFIED_CLAIMS_MAX]
    ]
    return fields


def _token_request_rejected(
    error: str,
    grant_type: str | None,
    client_id: str | None,
    detail: str,
    *,
    tell_client: bool = False,
    extra_log_fields: dict[str, Any] | None = None,
) -> JSONResponse:
    """Answer a rejected token request with an RFC 6749 section 5.2 error and log it.

    ``detail`` names the specific cause, so someone reading the log can tell
    the rejections that share one ``error`` code apart without the source.
    Only the grant type, client id, error code and detail are logged: the
    form carries codes, verifiers and assertions that must never reach the
    log. ``detail`` goes to the client as ``error_description`` only when
    ``tell_client`` is set: a client is told which parameter it left out, but
    not which part of an ``invalid_grant`` check failed, since that would
    tell a caller holding a stolen code what to change next.
    ``extra_log_fields`` adds log-only fields; the caller vouches they hold
    no secret.
    """
    log.info(
        "mcp_oauth.token.rejected",
        grant_type=grant_type,
        client_id=client_id,
        reason=error,
        detail=detail,
        **(extra_log_fields or {}),
    )
    body = {"error": error}
    if tell_client:
        body["error_description"] = detail
    return JSONResponse(body, status_code=status.HTTP_400_BAD_REQUEST)


def _missing_token_parameter(
    name: str, grant_type: str | None, client_id: str | None
) -> JSONResponse:
    """Answer a token request that omits a required parameter with ``invalid_request``."""
    return _token_request_rejected(
        "invalid_request",
        grant_type,
        client_id,
        f"missing parameter: {name}",
        tell_client=True,
    )


@router.post(
    "/oauth/token",
    summary="Redeem an MCP OAuth bootstrap authorization code for a PAT",
)
async def token(
    request: Request,
    grant_type: Annotated[str | None, Form()] = None,
    code: Annotated[str | None, Form()] = None,
    redirect_uri: Annotated[str | None, Form()] = None,
    client_id: Annotated[str | None, Form()] = None,
    code_verifier: Annotated[str | None, Form()] = None,
    assertion: Annotated[str | None, Form()] = None,
    subject_token: Annotated[str | None, Form()] = None,
) -> Response:
    """Validate the redeemed code, PKCE verifier, and client/redirect_uri match, then mint and return a PAT as ``access_token``.

    The PAT is minted here -- on redemption -- not eagerly at consent, so a
    code that is never redeemed (browser closed, network failure) never
    produces an unclaimed credential. It is a permission PAT with the grant
    and lifetime the user approved. The mint shares
    ``POST /v1/tokens``'s rate limit; past it the answer is a 429 and the
    code is already spent, so the client restarts the flow after the wait.

    Every parameter is optional at the FastAPI layer so a malformed request
    reaches the RFC 6749 section 5.2 error answers below instead of FastAPI's
    422 validation body, which OAuth clients cannot interpret.
    """
    if grant_type is None:
        return _missing_token_parameter("grant_type", grant_type, client_id)
    if grant_type != "authorization_code":
        extra: dict[str, Any] = {}
        if grant_type == "urn:ietf:params:oauth:grant-type:jwt-bearer":
            extra = _unverified_assertion_fields(assertion)
        elif grant_type == "urn:ietf:params:oauth:grant-type:token-exchange":
            extra = _unverified_assertion_fields(subject_token)
        return _token_request_rejected(
            "unsupported_grant_type",
            grant_type,
            client_id,
            "grant type is not supported; only authorization_code is",
            extra_log_fields=extra,
        )
    # One explicit check per field so mypy narrows each to str below.
    if code is None:
        return _missing_token_parameter("code", grant_type, client_id)
    if redirect_uri is None:
        return _missing_token_parameter("redirect_uri", grant_type, client_id)
    if client_id is None:
        return _missing_token_parameter("client_id", grant_type, client_id)
    if code_verifier is None:
        return _missing_token_parameter("code_verifier", grant_type, client_id)

    try:
        record = await _auth_code_store(request).consume(code)
    except SharedStateUnavailableError:
        # Fail closed: without the shared store a replayed code could redeem
        # on a second replica, and RFC 6749 §4.1.2 requires single use.
        # invalid_grant is the only RFC 6749 §5.2 error that fits; the code is
        # not consumed, so the client may retry or restart the flow.
        log.exception("mcp_oauth.token_refused_shared_state_unavailable")
        return JSONResponse(
            {
                "error": "invalid_grant",
                "error_description": "authorization code could not be verified; "
                "restart the authorization flow",
            },
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if record is None:
        return _token_request_rejected(
            "invalid_grant",
            grant_type,
            client_id,
            "authorization code is unknown, expired, or already redeemed",
        )
    if record.client_id != client_id or record.redirect_uri != redirect_uri:
        return _token_request_rejected(
            "invalid_grant",
            grant_type,
            client_id,
            "client_id or redirect_uri differs from the authorization request",
        )
    if not _pkce_challenge_matches(code_verifier, record.code_challenge):
        return _token_request_rejected(
            "invalid_grant",
            grant_type,
            client_id,
            "code_verifier does not match the code_challenge",
        )

    # Always a new PAT, named as the user chose or after the client (see
    # TokenService.mint_for_client), with the bootstrap's own naming rules
    # but POST /v1/tokens's rate limit and audit record.
    try:
        pat = await get_broker_state(request).tokens.mint_for_client(
            record.principal_id,
            client_id=record.client_id,
            client_name=record.client_name,
            permissions=record.permissions,
            expires_in_days=record.expires_in_days,
            name=record.token_name,
            note=record.token_note,
        )
    except TokenMintRateLimitedError as exc:
        # RFC 6749 section 5.2 has no rate-limit error for the token
        # endpoint; temporarily_unavailable (section 4.1.2.1) is the
        # registered code that says "try again later" without telling the
        # client its grant is bad, which invalid_grant would. The wait is
        # the same Retry-After header and body fields as /v1's 429.
        log_rate_limited(
            subject=record.principal_id,
            limiter=RateLimiter.PAT_MINT,
            retry_after_seconds=exc.retry_after_seconds,
        )
        return JSONResponse(
            {
                "error": "temporarily_unavailable",
                "error_description": f"{exc.detail} Then restart the "
                "authorization flow; this authorization code is used up.",
                "retry_after_seconds": exc.retry_after_seconds,
                "retry_at": retry_at_timestamp(exc.retry_after_seconds),
            },
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )
    return JSONResponse(
        {
            "access_token": pat,
            "token_type": "Bearer",
            "expires_in": record.expires_in_days * 86400,
        }
    )
