from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated
from urllib.parse import urlencode

import httpx2
import structlog
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import JSONResponse, RedirectResponse

from af_mcp_broker.api.auth import keycloak_dependency
from af_mcp_broker.broker_state import get_broker_state, get_state_settings
from af_mcp_broker.config import (
    Settings,  # noqa: TC001 -- FastAPI resolves the dependency annotations at runtime
)
from af_mcp_broker.credentials.errors import VersionConflictError
from af_mcp_broker.credentials.oauth21 import (
    OAuth21Provider,
    TokenStore,
    normalize_token_response,
)
from af_mcp_broker.logging import current_request_id
from af_mcp_broker.oauth_state import (
    NONCE_COOKIE_NAME,
    NONCE_COOKIE_PATH,
    STATE_TOKEN_TTL_SECONDS,
    StateTokenError,
    append_linked_error_params,
    append_linked_query_param,
    build_state_token,
    decrypt_state_token,
    generate_nonce,
    generate_pkce_pair,
    sanitize_return_url,
)
from af_mcp_broker.principal import Principal

if TYPE_CHECKING:
    from cryptography.fernet import Fernet

log = structlog.get_logger(__name__)

router = APIRouter(tags=["oauth21"])

# The callback lives on its own router, mounted in api/router.py WITHOUT the
# maintenance-mode dependency -- that dependency resolves its caller via
# keycloak_dependency to check for admin-bypass, and the browser redirect
# back from a backend AS can never carry a Keycloak bearer token, so every
# callback 401'd as "Not authenticated" before the handler ran when this
# route was still on the gated router. See callback()'s docstring for how
# the route authenticates the flow instead.
callback_router = APIRouter(tags=["oauth21"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _oauth21_providers(request: Request) -> dict[str, OAuth21Provider]:
    identity_providers = get_broker_state(request).identity_providers
    providers = {
        alias: p
        for alias, p in identity_providers.items()
        if isinstance(p, OAuth21Provider)
    }
    if not providers:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No OAuth 2.1 providers are configured",
        )
    return providers


def _resolve_provider(request: Request, alias: str) -> OAuth21Provider:
    provider = _oauth21_providers(request).get(alias)
    if provider is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown OAuth 2.1 provider alias {alias!r}",
        )
    return provider


def _token_store(request: Request) -> TokenStore:
    store = get_broker_state(request).oauth21_token_store
    if store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="OAuth 2.1 token store is not configured",
        )
    return store


def _state_cipher(request: Request) -> Fernet:
    cipher = get_broker_state(request).oauth21_state_cipher
    if cipher is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="OAuth 2.1 state encryption is not configured",
        )
    return cipher


def _callback_url(settings: Settings, alias: str) -> str:
    """Return the broker's own callback URL for *alias*, on its canonical public origin.

    Deliberately *not* derived from ``request.url_for`` (request-relative):
    the same broker deployment is reachable through more than one ingress
    host, so a request-relative callback would land on whichever host the
    authorize/callback request happened to arrive through. That breaks two
    invariants that must hold regardless of request path: this URL must
    match the ``redirect_uris`` the broker advertises in its CIMD document
    (see ``api/wellknown.py``), and the callback must share an origin with
    the authorize call so the host-only nonce cookie set there is actually
    sent back here.
    """
    return f"{settings.broker_public_origin.rstrip('/')}/v1/oauth/callback/{alias}"


def _prefers_json(accept: str) -> bool:
    """Decide whether the caller wants a JSON body instead of a redirect.

    A full RFC 7231 media-range parser (wildcards, ``q=`` weighting) is
    overkill for this one call site — the only two callers are the portal
    SPA (which always sends a bare ``Accept: application/json``) and a human
    with ``curl``/a browser (``text/html`` or no header at all). This walks
    the comma-separated media types in the order the client listed them and
    returns on the first of ``application/json``/``text/html``/``*/*`` seen,
    so an explicit preference for JSON ahead of html still wins even when
    both are present. Missing/empty header falls back to the existing
    302 (browser-navigable) behavior.
    """
    if not accept:
        return False
    parts = [p.split(";")[0].strip().lower() for p in accept.split(",")]
    for p in parts:
        if p == "application/json":
            return True
        if p in ("text/html", "*/*"):
            return False
    return False


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


_TOKEN_ERROR_LOG_MAX_CHARS = 200


def _token_error_fields(resp: httpx2.Response) -> dict[str, str]:
    """Pull the RFC 6749 §5.2 ``error``/``error_description`` out of a failed token response, truncated for logging.

    An error response carries no tokens, but the raw body is never logged: a
    non-conforming server (or an interposed challenge page) can put anything
    in it. A body that is not a JSON object, or a field that is not a string,
    yields no field.
    """
    try:
        body = resp.json()
    except ValueError:
        return {}
    if not isinstance(body, dict):
        return {}
    return {
        field: value[:_TOKEN_ERROR_LOG_MAX_CHARS]
        for field in ("error", "error_description")
        if isinstance(value := body.get(field), str)
    }


def _link_error_redirect(
    return_url: str,
    alias: str,
    error: str,
    *,
    error_description: str | None = None,
    error_uri: str | None = None,
) -> RedirectResponse:
    """Send the browser back to the portal with the link failure, and drop the nonce cookie."""
    response = RedirectResponse(
        url=append_linked_error_params(
            return_url,
            alias,
            error,
            error_description=error_description,
            error_uri=error_uri,
        ),
        status_code=status.HTTP_302_FOUND,
    )
    response.delete_cookie(NONCE_COOKIE_NAME, path=NONCE_COOKIE_PATH)
    return response


def _server_error_redirect(return_url: str, alias: str) -> RedirectResponse:
    """Redirect a failure of the broker's own link step, quoting the request id so the user can report it."""
    return _link_error_redirect(
        return_url,
        alias,
        "server_error",
        error_description=(
            f"The broker could not complete the link (ref: {current_request_id()})."
        ),
    )


@dataclass(frozen=True)
class _CallbackSuccess:
    """A backend AS redirect carrying the authorization ``code``."""

    code: str


@dataclass(frozen=True)
class _CallbackFailure:
    """A backend AS redirect carrying an OAuth ``error`` (OAuth 2.1 §4.1.2.1)."""

    error: str
    error_description: str | None
    error_uri: str | None


def _parse_callback_outcome(
    code: str | None,
    error: str | None,
    error_description: str | None,
    error_uri: str | None,
) -> _CallbackSuccess | _CallbackFailure:
    """Classify the callback's query parameters; ``error`` wins over ``code``, and neither is a 400."""
    if error is not None:
        return _CallbackFailure(error, error_description, error_uri)
    if code is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing code or error in callback",
        )
    return _CallbackSuccess(code)


@router.get(
    "/oauth/authorize/{alias}",
    summary="Begin an OAuth 2.1 account-linking flow",
)
async def authorize(
    alias: str,
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
    settings: Annotated[Settings, Depends(get_state_settings)],
    return_path: Annotated[str | None, Query(alias="return")] = None,
) -> Response:
    """Send the browser to *alias*'s backend authorization server.

    Generates a PKCE verifier/challenge pair and a random nonce, encrypts
    them (plus the initiating principal's subject and the sanitized return
    path) into the ``state`` parameter, and sets the nonce as an HttpOnly
    cookie.

    Content-negotiated on ``Accept`` (see ``_prefers_json``): a plain
    top-level browser navigation can't carry the JS-held Bearer this route
    requires, so the portal SPA must fetch this endpoint itself (with its
    Bearer and ``Accept: application/json``) and then navigate the browser
    to the ``authorize_url`` it gets back, rather than navigating here
    directly. ``curl``/manual browser testing keep working unchanged via the
    302 fallback.
    """
    provider = _resolve_provider(request, alias)

    try:
        return_url = sanitize_return_url(return_path)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc

    verifier, challenge = generate_pkce_pair()
    nonce = generate_nonce()
    state = build_state_token(
        _state_cipher(request),
        iss=settings.oauth21_effective_state_issuer,
        sub=principal.subject,
        alias=alias,
        pkce_verifier=verifier,
        return_url=return_url,
        nonce=nonce,
    )

    redirect_uri = _callback_url(settings, alias)
    query = urlencode(
        {
            "client_id": provider.client_id,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "redirect_uri": redirect_uri,
            "scope": provider.scope,
            "response_type": "code",
        }
    )
    authorize_url = f"{provider.authorization_endpoint}?{query}"

    response: Response
    if _prefers_json(request.headers.get("accept", "")):
        response = JSONResponse({"authorize_url": authorize_url})
    else:
        response = RedirectResponse(
            url=authorize_url, status_code=status.HTTP_302_FOUND
        )
    response.set_cookie(
        NONCE_COOKIE_NAME,
        nonce,
        max_age=STATE_TOKEN_TTL_SECONDS,
        httponly=True,
        secure=True,
        samesite="lax",
        path=NONCE_COOKIE_PATH,
    )
    return response


@callback_router.get(
    "/oauth/callback/{alias}",
    name="oauth21_callback",
    summary="Complete an OAuth 2.1 account-linking flow",
)
async def callback(
    alias: str,
    state: str,
    request: Request,
    settings: Annotated[Settings, Depends(get_state_settings)],
    code: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
    error_uri: str | None = None,
) -> Response:
    """Receive the authorization code from a backend AS and store the resulting token pair -- or, if the backend AS itself failed, redirect the browser back to the portal with the failure surfaced instead of a raw validation error.

    Unlike every other ``/v1`` route, this one carries no ``Authorization:
    Bearer`` header and is **not** gated by ``keycloak_dependency``. It
    cannot be: the redirect back from a third-party authorization server has
    no way to attach the user's Keycloak bearer token, and the browser may
    land here in a context that never held one. Per issue #66's state-token
    design, this route authenticates *continuity of an already-authenticated
    flow*, not the user directly — possession of a ``state`` token that
    decrypts under the broker's own key, has not expired, is self-audienced
    (``iss == aud`` == this deployment), and whose embedded nonce matches the
    ``oauth_state_nonce`` cookie set by ``/v1/oauth/authorize/{alias}`` in
    the same browser together prove this callback continues a flow that
    *was* authenticated at authorize-time. It is not an authentication
    endpoint in its own right.

    Per OAuth 2.1 §4.1.2.1, the backend AS's redirect back here carries
    *either* ``code`` on success *or* ``error`` (plus optional
    ``error_description``/``error_uri``) on failure — never both. ``code``
    is therefore optional at the FastAPI level: a backend AS's own
    downstream failure (e.g. rucio-mcp's outbound call to Rucio auth
    401ing) surfaces exactly this way, with ``code`` omitted entirely, and a
    naive required ``code: str`` parameter would bounce that off FastAPI's
    request validation as a 422 before this handler — and its OAuth-aware
    error handling below — ever ran.
    """
    provider = _resolve_provider(request, alias)

    # A compliant AS always sends one or the other. Don't attempt to decrypt
    # state for a request with neither -- we have no reason to trust a request
    # shaped like this came from the AS at all.
    outcome = _parse_callback_outcome(code, error, error_description, error_uri)

    cookie_nonce = request.cookies.get(NONCE_COOKIE_NAME)
    if cookie_nonce is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing OAuth state nonce cookie",
        )

    try:
        payload = decrypt_state_token(
            _state_cipher(request),
            state,
            expected_iss=settings.oauth21_effective_state_issuer,
        )
    except StateTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc

    if payload.nonce != cookie_nonce:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth state nonce does not match cookie",
        )
    if payload.alias != alias:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth state alias does not match callback URL",
        )

    if isinstance(outcome, _CallbackFailure):
        log.warning(
            "oauth21.callback.backend_error",
            alias=alias,
            subject=payload.sub,
            error=outcome.error,
            error_description=outcome.error_description,
        )
        return _link_error_redirect(
            payload.return_url,
            alias,
            outcome.error,
            error_description=outcome.error_description,
            error_uri=outcome.error_uri,
        )

    redirect_uri = _callback_url(settings, alias)
    try:
        resp = await get_broker_state(request).http_client.post(
            provider.token_endpoint,
            data={
                "grant_type": "authorization_code",
                "code": outcome.code,
                "redirect_uri": redirect_uri,
                "code_verifier": payload.pkce_verifier,
                **provider.client_auth_params(),
            },
            timeout=10.0,
        )
    except httpx2.TransportError as exc:
        # Connection failures and timeouts: no response, so no upstream_status.
        log.warning(
            "oauth21.callback.token_endpoint_unreachable",
            alias=alias,
            subject=payload.sub,
            error=str(exc),
            exc_type=type(exc).__name__,
        )
        return _server_error_redirect(payload.return_url, alias)
    if resp.status_code >= status.HTTP_400_BAD_REQUEST:
        log.warning(
            "oauth21.callback.token_exchange_failed",
            alias=alias,
            subject=payload.sub,
            upstream_status=resp.status_code,
            **_token_error_fields(resp),
        )
        return _server_error_redirect(payload.return_url, alias)

    try:
        cred = normalize_token_response(
            resp.json(),
            alias=alias,
            subject=payload.sub,
            issuer=provider.issuer,
            token_endpoint=provider.token_endpoint,
        )

        store = _token_store(request)
        try:
            await store.write_cas(payload.sub, alias, cred, expected_version=None)
        except VersionConflictError:
            # User already had an entry for this alias (re-linking). Treat it as
            # an in-place update against whatever version is currently stored.
            existing = await store.get(payload.sub, alias)
            expected_version = existing[1] if existing is not None else None
            await store.write_cas(
                payload.sub, alias, cred, expected_version=expected_version
            )
    except Exception as exc:
        # The traceback, which holds the exception message, is logged in full
        # so a failure from outside the application is never hidden. The
        # message is not repeated as `error` (one report per exception, see
        # test_logging_conventions.py); the provider's response is not logged.
        log.exception(
            "oauth21.callback.link_failed",
            alias=alias,
            subject=payload.sub,
            exc_type=type(exc).__name__,
        )
        return _server_error_redirect(payload.return_url, alias)

    log.info("oauth21.callback.linked", alias=alias, subject=payload.sub)
    broker = get_broker_state(request)
    broker.credential_cache.notify_identity_linked(
        payload.sub, alias, broker.identity_provider_configs
    )

    # Tell the portal which provider was just linked so the Identities page
    # can show a confirmation banner without an extra round trip — appended
    # rather than assumed-absent since return_url may already carry its own
    # query string.
    redirect_url = append_linked_query_param(payload.return_url, alias)
    response = RedirectResponse(url=redirect_url, status_code=status.HTTP_302_FOUND)
    response.delete_cookie(NONCE_COOKIE_NAME, path=NONCE_COOKIE_PATH)
    return response
