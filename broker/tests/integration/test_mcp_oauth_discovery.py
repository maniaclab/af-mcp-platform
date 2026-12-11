"""Tests for MCP OAuth discovery + PAT bootstrap (issue #140).

Covers the ground rules laid out for this issue:

* both protected-resource metadata paths return valid metadata naming the
  broker as the authorization server
* the authorization-server metadata advertises CIMD support
* an unauthenticated /mcp request returns 401 carrying a WWW-Authenticate
  whose resource_metadata pointer actually resolves
* a full authorize -> Keycloak callback -> token round trip yields a working
  PAT that then authenticates against /mcp
* that PAT appears in GET /v1/tokens with a sensible name
* a PAT from bootstrap is still rejected on /v1
* PKCE and state are validated (a tampered or replayed state is rejected)
* the callback enforces the `mcp-gateway` audience gate (issue #245): the
  login exchange's access token must verify against the broker's
  resource-server audience, or the flow ends in `access_denied` with no PAT
  minted and no auth code stored -- fail-closed when the access token is
  missing, garbage, expired, or lacks the audience
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import httpx2
import jwt
import pytest
import structlog
from conftest import configure_keyless_env
from cryptography.fernet import Fernet
from mcp_oauth_discovery_support import (
    ISSUER,
)
from structlog.testing import capture_logs

from af_mcp_broker import retry_after
from af_mcp_broker.api import mcp_oauth
from af_mcp_broker.api.auth import keycloak_dependency
from af_mcp_broker.app import app
from af_mcp_broker.mcp_auth_codes import McpAuthCodeRecord
from af_mcp_broker.oauth_state import build_mcp_authorize_state, generate_pkce_pair
from af_mcp_broker.token_registry import _MAX_MINTS_PER_HOUR

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from tests.conftest import RsaKey
JWKS_URI = "https://keycloak.test/realms/connect/protocol/openid-connect/certs"
BROKER_ORIGIN = "https://mcp.af.example.org"
LOGIN_CLIENT_ID = "mcp-login-client"
LOGIN_CLIENT_SECRET = "mcp-login-secret"
MCP_CLIENT_ID = "https://93.184.216.34/.well-known/oauth-client"
MCP_REDIRECT_URI = "http://localhost:54321/callback"
MCP_VERIFIER, MCP_CHALLENGE = generate_pkce_pair()
# Settings.oidc_audience's default -- the resource-server audience the
# bootstrap callback verifies the login exchange's access token against
# (issue #245), same as conftest's AUDIENCE.
GATEWAY_AUDIENCE = "mcp-gateway"


class _FakeMcpOAuthHttpClient:
    """Fake httpx2 client serving the MCP client's CIMD document and Keycloak's token endpoint, for monkeypatching ``af_mcp_broker.api.mcp_oauth.get_http_client``."""

    def __init__(
        self,
        cimd_doc: dict[str, Any],
        id_token: str,
        access_token: str | None = None,
    ) -> None:
        self.cimd_doc = cimd_doc
        self.id_token = id_token
        # None simulates a Keycloak response with no access_token at all --
        # the key is omitted from the token-endpoint response entirely.
        self.access_token = access_token
        self.token_calls: list[dict[str, Any]] = []
        self.token_status_code = 200

    async def get(self, url: str, **_: Any) -> httpx2.Response:
        return httpx2.Response(
            200, json=self.cimd_doc, request=httpx2.Request("GET", url)
        )

    async def post(self, url: str, data: dict[str, Any], **_: Any) -> httpx2.Response:
        self.token_calls.append({"url": url, "data": data})
        body: dict[str, Any] = {"id_token": self.id_token}
        if self.access_token is not None:
            body["access_token"] = self.access_token
        return httpx2.Response(
            self.token_status_code,
            json=body,
            request=httpx2.Request("POST", url),
        )


def _configure_env(monkeypatch: pytest.MonkeyPatch, fernet_key: str) -> None:
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("BROKER_STATE_KEY", fernet_key)
    monkeypatch.setenv("BROKER_PUBLIC_ORIGIN", BROKER_ORIGIN)
    monkeypatch.setenv("TOKEN_MINT_CLIENT_ID", LOGIN_CLIENT_ID)
    monkeypatch.setenv("TOKEN_MINT_CLIENT_SECRET", LOGIN_CLIENT_SECRET)


def _cimd_doc() -> dict[str, Any]:
    return {
        "client_id": MCP_CLIENT_ID,
        "redirect_uris": [MCP_REDIRECT_URI],
        "client_name": "Test MCP Client",
    }


# ---------------------------------------------------------------------------
# Discovery metadata
# ---------------------------------------------------------------------------


def test_protected_resource_metadata_root_names_broker_as_as(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    monkeypatch.setenv("BROKER_PUBLIC_ORIGIN", BROKER_ORIGIN)

    with app_client_factory() as (client, _):
        # Single-origin deployment: the request's own host matches
        # BROKER_PUBLIC_ORIGIN. See
        # test_protected_resource_metadata_resource_is_request_host_not_public_origin
        # for the split-host (hosts.mcp != hosts.portal) case this must NOT do.
        resp: Any = client.get(
            "/.well-known/oauth-protected-resource",
            headers={"Host": "mcp.af.example.org", "X-Forwarded-Proto": "https"},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["resource"] == f"{BROKER_ORIGIN}/mcp"
    assert body["authorization_servers"] == [BROKER_ORIGIN]


def test_protected_resource_metadata_mcp_suffixed_matches_root(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    monkeypatch.setenv("BROKER_PUBLIC_ORIGIN", BROKER_ORIGIN)

    with app_client_factory() as (client, _):
        root: Any = client.get("/.well-known/oauth-protected-resource")
        suffixed: Any = client.get("/.well-known/oauth-protected-resource/mcp")

    assert suffixed.status_code == 200, suffixed.text
    assert suffixed.json() == root.json()


def test_protected_resource_metadata_resource_is_request_host_not_public_origin(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    """Regression: AF's real deployment serves /mcp on two Ingress hosts
    (hosts.mcp and hosts.portal, see docs/architecture.md) behind a single
    BROKER_PUBLIC_ORIGIN pointed at the portal (values.yaml's
    broker.publicOrigin comment -- it must be the portal SPA's own origin for
    the OAuth nonce cookie). RFC 9728's ``resource`` must identify the host
    the client actually queried, not the broker's fixed OAuth-canonical
    origin: a client that connected to hosts.mcp and validates ``resource``
    against that URL must not get hosts.portal back, or discovery fails
    closed -- exactly the mismatch reported against the live deployment.
    """
    portal_origin = "https://mcp-portal.af.example.org"
    monkeypatch.setenv("BROKER_PUBLIC_ORIGIN", portal_origin)

    with app_client_factory() as (client, _):
        resp: Any = client.get(
            "/.well-known/oauth-protected-resource",
            headers={"Host": "mcp.af.example.org", "X-Forwarded-Proto": "https"},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["resource"] == "https://mcp.af.example.org/mcp"
    assert body["authorization_servers"] == [portal_origin]


def test_protected_resource_metadata_503_when_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_client_factory: Callable[..., Any],
) -> None:
    configure_keyless_env(monkeypatch, tmp_path)
    with app_client_factory() as (client, _):
        resp: Any = client.get("/.well-known/oauth-protected-resource")

    assert resp.status_code == 503
    assert resp.json()["detail"] == "MCP OAuth discovery metadata is not configured"


def test_authorization_server_metadata_advertises_cimd(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    monkeypatch.setenv("BROKER_PUBLIC_ORIGIN", BROKER_ORIGIN)

    with app_client_factory() as (client, _):
        resp: Any = client.get("/.well-known/oauth-authorization-server")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["issuer"] == BROKER_ORIGIN
    assert body["authorization_endpoint"] == f"{BROKER_ORIGIN}/v1/oauth/authorize"
    assert body["token_endpoint"] == f"{BROKER_ORIGIN}/v1/oauth/token"
    assert body["client_id_metadata_document_supported"] is True
    assert "S256" in body["code_challenge_methods_supported"]


def test_mcp_401_carries_resolvable_resource_metadata(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    monkeypatch.setenv("BROKER_PUBLIC_ORIGIN", BROKER_ORIGIN)
    # Single-origin deployment: the request's own host matches
    # BROKER_PUBLIC_ORIGIN, so the WWW-Authenticate pointer (built from this
    # request's own host, not the static BROKER_PUBLIC_ORIGIN -- see
    # identity_mw.py's _www_authenticate_header) resolves to the same value
    # either way. Both requests below must carry it, since each is
    # independently host-derived.
    request_headers = {"Host": "mcp.af.example.org", "X-Forwarded-Proto": "https"}

    with app_client_factory() as (client, _):
        resp: Any = client.post(
            "/mcp/",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "0"},
                },
            },
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                **request_headers,
            },
        )
        assert resp.status_code == 401, resp.text
        www_auth = resp.headers["www-authenticate"]
        assert "resource_metadata=" in www_auth
        metadata_url = www_auth.split("resource_metadata=", 1)[1].strip('"')
        assert (
            metadata_url == f"{BROKER_ORIGIN}/.well-known/oauth-protected-resource/mcp"
        )

        metadata_resp: Any = client.get(
            urlparse(metadata_url).path, headers=request_headers
        )

    assert metadata_resp.status_code == 200, metadata_resp.text
    assert metadata_resp.json()["resource"] == f"{BROKER_ORIGIN}/mcp"


# ---------------------------------------------------------------------------
# /oauth/authorize must never require a Keycloak bearer token
# ---------------------------------------------------------------------------


def test_authorize_never_calls_keycloak_dependency(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
) -> None:
    """Regression: /v1/oauth/authorize is the *start* of authentication -- an
    MCP client (or browser) with no credential at all lands here first (see
    this module's own docstring) -- so it must never be wired behind a
    dependency that itself requires a Keycloak bearer token.

    Every other test in this module (like every route test in this codebase)
    runs through app_client_factory's blanket
    ``app.dependency_overrides[keycloak_dependency] = ...``, which would
    silently mask this route ending up gated by require_not_in_maintenance
    (whose admin-bypass check resolves the caller via keycloak_dependency)
    the way api/router.py's mcp_oauth.router inclusion regressed to in
    b98af52. This test removes that override for this one call, so an actual
    credential-less request is what drives the response: it must 302 to
    Keycloak, not 401 "Not authenticated".
    """

    fernet_key = Fernet.generate_key().decode()
    _configure_env(monkeypatch, fernet_key)
    fake_client = _FakeMcpOAuthHttpClient(_cimd_doc(), id_token="unused")
    monkeypatch.setattr(
        "af_mcp_broker.app.build_http_client", lambda _stack: fake_client
    )
    _, mcp_challenge = generate_pkce_pair()

    with app_client_factory() as (client, _state):
        client.app.dependency_overrides.pop(keycloak_dependency, None)
        resp = client.get(
            "/v1/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": MCP_CLIENT_ID,
                "redirect_uri": MCP_REDIRECT_URI,
                "state": "client-state-1",
                "code_challenge": mcp_challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
    assert resp.status_code == 302, resp.text
    assert resp.headers["location"].startswith(ISSUER)


# ---------------------------------------------------------------------------
# Full authorize -> Keycloak callback -> token round trip
# ---------------------------------------------------------------------------


def test_full_bootstrap_round_trip_yields_working_pat(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    sig_key: RsaKey,
    prime_jwks: Callable[[list[dict[str, Any]]], None],
    static_principal_cache: tuple[Any, Any],
    make_principal: Callable[..., Any],
) -> None:
    fernet_key = Fernet.generate_key().decode()
    _configure_env(monkeypatch, fernet_key)
    prime_jwks([sig_key.jwk])

    subject = "kc-sub-abc123"
    now = int(time.time())
    id_token = sig_key.sign(
        {
            "sub": subject,
            "iss": ISSUER,
            "aud": LOGIN_CLIENT_ID,
            "iat": now,
            "exp": now + 300,
        }
    )
    # An entitled user's access token: Keycloak stamped the broker's
    # resource-server audience on it (issue #245's gate lets this through).
    access_token = sig_key.sign(
        {
            "sub": subject,
            "iss": ISSUER,
            "aud": GATEWAY_AUDIENCE,
            "iat": now,
            "exp": now + 300,
        }
    )
    fake_client = _FakeMcpOAuthHttpClient(
        _cimd_doc(), id_token, access_token=access_token
    )
    monkeypatch.setattr(
        "af_mcp_broker.app.build_http_client", lambda _stack: fake_client
    )

    mcp_verifier, mcp_challenge = generate_pkce_pair()

    # The lifespan hands the principal cache to /mcp's AsgiAuthMiddleware, which
    # resolves a PAT's authority through it -- build it as a directory-backed
    # cache that needs no real Keycloak, same seam
    # test_mcp_middleware_identity.py's own PAT tests use.
    monkeypatch.setattr(
        "af_mcp_broker.app.build_principal_cache",
        lambda *_args, **_kwargs: static_principal_cache[0],
    )

    with app_client_factory() as (client, state):
        authorize_resp: Any = client.get(
            "/v1/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": MCP_CLIENT_ID,
                "redirect_uri": MCP_REDIRECT_URI,
                "state": "client-state-1",
                "code_challenge": mcp_challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        assert authorize_resp.status_code == 302, authorize_resp.text
        kc_location = authorize_resp.headers["location"]
        assert kc_location.startswith(f"{ISSUER}/protocol/openid-connect/auth?")
        kc_query = parse_qs(urlparse(kc_location).query)
        assert kc_query["client_id"] == [LOGIN_CLIENT_ID]
        # The login leg asks Keycloak for the broker audience explicitly --
        # redundant while the scope is attached as Default on the login
        # client, but load-bearing if that's ever flipped to Optional.
        assert kc_query["scope"] == [f"openid {GATEWAY_AUDIENCE}"]
        broker_state = kc_query["state"][0]

        # TestClient's cookie jar won't carry a `Secure` cookie back over
        # the plain-http testserver, so extract and re-set it explicitly --
        # same workaround test_oauth21.py's own callback tests already use
        # for the sibling NONCE_COOKIE_NAME cookie.
        nonce_cookie = authorize_resp.cookies.get("mcp_oauth_state_nonce")
        assert nonce_cookie is not None
        client.cookies.set(
            "mcp_oauth_state_nonce",
            nonce_cookie,
            path="/v1/oauth/keycloak-login/callback",
        )

        callback_resp: Any = client.get(
            "/v1/oauth/keycloak-login/callback",
            params={"code": "keycloak-auth-code-1", "state": broker_state},
            follow_redirects=False,
        )
        assert callback_resp.status_code == 302, callback_resp.text
        mcp_location = callback_resp.headers["location"]
        assert mcp_location.startswith(f"{MCP_REDIRECT_URI}?")
        mcp_query = parse_qs(urlparse(mcp_location).query)
        assert mcp_query["state"] == ["client-state-1"]
        mcp_code = mcp_query["code"][0]

        # Keycloak's token endpoint was actually called, with the broker's
        # own PKCE verifier and confidential-client secret.
        assert len(fake_client.token_calls) == 1
        sent = fake_client.token_calls[0]["data"]
        assert sent["client_id"] == LOGIN_CLIENT_ID
        assert sent["client_secret"] == LOGIN_CLIENT_SECRET
        assert sent["code"] == "keycloak-auth-code-1"

        token_resp: Any = client.post(
            "/v1/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": mcp_code,
                "redirect_uri": MCP_REDIRECT_URI,
                "client_id": MCP_CLIENT_ID,
                "code_verifier": mcp_verifier,
            },
        )
        assert token_resp.status_code == 200, token_resp.text
        token_body = token_resp.json()
        assert token_body["token_type"] == "Bearer"
        pat = token_body["access_token"]
        assert pat.startswith("mcp_pat_")

        # The PAT authenticates against /mcp (no 401 for a missing/invalid
        # bearer this time -- AsgiAuthMiddleware recognizes the mcp_pat_
        # prefix and resolves it via the PAT store + principal cache).
        mcp_resp: Any = client.post(
            "/mcp/",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "0"},
                },
            },
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {pat}",
            },
        )
        assert mcp_resp.status_code != 401, mcp_resp.text

        # The PAT appears in GET /v1/tokens (still gated by the fixture's
        # keycloak_dependency override -- this checks the *listing*, not the
        # bearer used to reach it) with a sensible name derived from the
        # MCP client's CIMD client_name. The override always answers with
        # state["principal"], so point it at the bootstrap principal to list
        # *their* tokens rather than the fixture's unrelated default.
        state["principal"] = make_principal(subject=subject)
        listing: Any = client.get("/v1/tokens")
        assert listing.status_code == 200, listing.text
        names = [row["name"] for row in listing.json()]
        assert "Test MCP Client" in names

        # A PAT minted via bootstrap must still be rejected on /v1 --
        # restore real keycloak_dependency validation for this one check
        # (the fixture otherwise overrides it to always succeed).

        app.dependency_overrides.pop(keycloak_dependency, None)
        v1_resp: Any = client.get(
            "/v1/tokens", headers={"Authorization": f"Bearer {pat}"}
        )
        assert v1_resp.status_code == 401, v1_resp.text


# ---------------------------------------------------------------------------
# The mcp-gateway audience gate on the Keycloak callback (issue #245)
# ---------------------------------------------------------------------------


def _drive_bootstrap_callback(client: Any) -> Any:
    """Drive /v1/oauth/authorize through the Keycloak callback and return the callback response.

    Shared plumbing for the entitlement-gate tests below -- assumes the test
    already configured the env (``_configure_env``) and monkeypatched
    ``get_http_client`` with a ``_FakeMcpOAuthHttpClient``.
    """
    _, mcp_challenge = generate_pkce_pair()
    authorize_resp: Any = client.get(
        "/v1/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": MCP_CLIENT_ID,
            "redirect_uri": MCP_REDIRECT_URI,
            "state": "client-state-1",
            "code_challenge": mcp_challenge,
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert authorize_resp.status_code == 302, authorize_resp.text
    broker_state = parse_qs(urlparse(authorize_resp.headers["location"]).query)[
        "state"
    ][0]
    # Same Secure-cookie workaround as the round-trip test above.
    nonce_cookie = authorize_resp.cookies.get("mcp_oauth_state_nonce")
    assert nonce_cookie is not None
    client.cookies.set(
        "mcp_oauth_state_nonce",
        nonce_cookie,
        path="/v1/oauth/keycloak-login/callback",
    )
    return client.get(
        "/v1/oauth/keycloak-login/callback",
        params={"code": "keycloak-auth-code-1", "state": broker_state},
        follow_redirects=False,
    )


def _assert_bootstrap_denied(callback_resp: Any, client: Any) -> None:
    """Assert the callback refused the login: ``access_denied`` redirect back to the MCP client, no authorization code stored, nonce cookie cleared."""
    assert callback_resp.status_code == 302, callback_resp.text
    location = callback_resp.headers["location"]
    assert location.startswith(f"{MCP_REDIRECT_URI}?")
    query = parse_qs(urlparse(location).query)
    assert query["error"] == ["access_denied"]
    assert query["state"] == ["client-state-1"]
    assert "code" not in query
    # No auth code issued means no PAT can ever be redeemed from this login
    # (the redirect carries no "code" -- asserted above).
    set_cookie = callback_resp.headers.get("set-cookie", "")
    assert "mcp_oauth_state_nonce=" in set_cookie
    assert "Max-Age=0" in set_cookie


def _valid_login_id_token(sig_key: RsaKey) -> str:
    """Return an id_token that passes ``_verify_keycloak_id_token`` -- the denial tests pair it with a *failing* access token, so a pass would prove the gate leaks regardless of check ordering."""
    now = int(time.time())
    return sig_key.sign(
        {
            "sub": "kc-sub-unentitled",
            "iss": ISSUER,
            "aud": LOGIN_CLIENT_ID,
            "iat": now,
            "exp": now + 300,
        }
    )


def test_keycloak_callback_denies_access_token_without_gateway_audience(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    sig_key: RsaKey,
    prime_jwks: Callable[[list[dict[str, Any]]], None],
) -> None:
    """A real login by a user Keycloak won't mint `mcp-gateway` for: the access token is valid in every respect except the audience."""
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    prime_jwks([sig_key.jwk])
    now = int(time.time())
    access_token = sig_key.sign(
        {
            "sub": "kc-sub-unentitled",
            "iss": ISSUER,
            "aud": "account",
            "iat": now,
            "exp": now + 300,
        }
    )
    fake_client = _FakeMcpOAuthHttpClient(
        _cimd_doc(), _valid_login_id_token(sig_key), access_token=access_token
    )
    monkeypatch.setattr(
        "af_mcp_broker.app.build_http_client", lambda _stack: fake_client
    )

    with app_client_factory() as (client, _):
        callback_resp = _drive_bootstrap_callback(client)
        _assert_bootstrap_denied(callback_resp, client)


def test_keycloak_callback_denies_missing_access_token(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    sig_key: RsaKey,
    prime_jwks: Callable[[list[dict[str, Any]]], None],
) -> None:
    """Fail closed: a token response with no access_token at all is a denial, not a pass."""
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    prime_jwks([sig_key.jwk])
    fake_client = _FakeMcpOAuthHttpClient(
        _cimd_doc(), _valid_login_id_token(sig_key), access_token=None
    )
    monkeypatch.setattr(
        "af_mcp_broker.app.build_http_client", lambda _stack: fake_client
    )

    with app_client_factory() as (client, _):
        callback_resp = _drive_bootstrap_callback(client)
        _assert_bootstrap_denied(callback_resp, client)


def test_keycloak_callback_denies_garbage_access_token(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    sig_key: RsaKey,
    prime_jwks: Callable[[list[dict[str, Any]]], None],
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    prime_jwks([sig_key.jwk])
    fake_client = _FakeMcpOAuthHttpClient(
        _cimd_doc(), _valid_login_id_token(sig_key), access_token="not-a-jwt"
    )
    monkeypatch.setattr(
        "af_mcp_broker.app.build_http_client", lambda _stack: fake_client
    )

    with app_client_factory() as (client, _):
        callback_resp = _drive_bootstrap_callback(client)
        _assert_bootstrap_denied(callback_resp, client)


def test_keycloak_callback_denies_expired_access_token(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    sig_key: RsaKey,
    prime_jwks: Callable[[list[dict[str, Any]]], None],
) -> None:
    """Even with the right audience, an expired access token is refused -- the gate is the full /v1 bearer verification, not an aud-claim peek."""
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    prime_jwks([sig_key.jwk])
    now = int(time.time())
    access_token = sig_key.sign(
        {
            "sub": "kc-sub-unentitled",
            "iss": ISSUER,
            "aud": GATEWAY_AUDIENCE,
            "iat": now - 600,
            "exp": now - 300,
        }
    )
    fake_client = _FakeMcpOAuthHttpClient(
        _cimd_doc(), _valid_login_id_token(sig_key), access_token=access_token
    )
    monkeypatch.setattr(
        "af_mcp_broker.app.build_http_client", lambda _stack: fake_client
    )

    with app_client_factory() as (client, _):
        callback_resp = _drive_bootstrap_callback(client)
        _assert_bootstrap_denied(callback_resp, client)


# ---------------------------------------------------------------------------
# PKCE / state tamper and replay rejection
# ---------------------------------------------------------------------------


def test_authorize_rejects_unregistered_redirect_uri(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    fake_client = _FakeMcpOAuthHttpClient(_cimd_doc(), "unused")
    monkeypatch.setattr(
        "af_mcp_broker.app.build_http_client", lambda _stack: fake_client
    )
    _, mcp_challenge = generate_pkce_pair()

    with app_client_factory() as (client, _):
        resp: Any = client.get(
            "/v1/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": MCP_CLIENT_ID,
                "redirect_uri": "http://localhost:1/not-registered",
                "state": "s",
                "code_challenge": mcp_challenge,
                "code_challenge_method": "S256",
            },
        )

    assert resp.status_code == 400
    assert resp.json()["detail"] == "redirect_uri is not registered for this client_id"


def test_authorize_rejects_missing_pkce(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    fake_client = _FakeMcpOAuthHttpClient(_cimd_doc(), "unused")
    monkeypatch.setattr(
        "af_mcp_broker.app.build_http_client", lambda _stack: fake_client
    )

    with app_client_factory() as (client, _):
        resp: Any = client.get(
            "/v1/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": MCP_CLIENT_ID,
                "redirect_uri": MCP_REDIRECT_URI,
                "state": "s",
                # code_challenge deliberately omitted
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )

    assert resp.status_code == 302
    query = parse_qs(urlparse(resp.headers["location"]).query)
    assert query["error"] == ["invalid_request"]


def test_keycloak_callback_rejects_tampered_state(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())

    with app_client_factory() as (client, _):
        # With the nonce cookie present, the state token itself is what is judged.
        client.cookies.set(
            "mcp_oauth_state_nonce", "n", path="/v1/oauth/keycloak-login/callback"
        )
        resp: Any = client.get(
            "/v1/oauth/keycloak-login/callback",
            params={"code": "some-code", "state": "not-a-real-state-token"},
        )

    assert resp.status_code == 400
    assert resp.json()["detail"] == "state token is invalid or expired"


def test_keycloak_callback_rejects_replayed_state_after_expiry(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    fernet_key = Fernet.generate_key().decode()
    _configure_env(monkeypatch, fernet_key)
    cipher = Fernet(fernet_key.encode())
    now = int(time.time())
    payload = {
        "iss": BROKER_ORIGIN,
        "aud": BROKER_ORIGIN,
        "pkce_verifier": "v",
        "mcp_client_id": MCP_CLIENT_ID,
        "mcp_redirect_uri": MCP_REDIRECT_URI,
        "mcp_state": "s",
        "mcp_code_challenge": "c",
        "mcp_client_name": "",
        "nonce": "n",
        "iat": now - 400,
        "exp": now - 100,
    }
    expired_state = cipher.encrypt_at_time(
        json.dumps(payload).encode(), now - 400
    ).decode()

    with app_client_factory() as (client, _):
        client.cookies.set(
            "mcp_oauth_state_nonce", "n", path="/v1/oauth/keycloak-login/callback"
        )
        resp: Any = client.get(
            "/v1/oauth/keycloak-login/callback",
            params={"code": "some-code", "state": expired_state},
        )

    assert resp.status_code == 400
    assert resp.json()["detail"] == "state token is invalid or expired"


def test_keycloak_callback_rejects_nonce_cookie_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
) -> None:
    fernet_key = Fernet.generate_key().decode()
    _configure_env(monkeypatch, fernet_key)
    cipher = Fernet(fernet_key.encode())
    state = build_mcp_authorize_state(
        cipher,
        iss=ISSUER,
        pkce_verifier="v",
        mcp_client_id=MCP_CLIENT_ID,
        mcp_redirect_uri=MCP_REDIRECT_URI,
        mcp_state="s",
        mcp_code_challenge="c",
        mcp_client_name="",
        nonce="real-nonce",
    )

    with app_client_factory() as (client, _):
        client.cookies.set(
            "mcp_oauth_state_nonce",
            "wrong-nonce",
            path="/v1/oauth/keycloak-login/callback",
        )
        resp: Any = client.get(
            "/v1/oauth/keycloak-login/callback",
            params={"code": "some-code", "state": state},
        )

    assert resp.status_code == 400
    assert resp.json()["detail"] == "OAuth state nonce does not match cookie"


def test_token_rejects_pkce_mismatch(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())

    with app_client_factory() as (client, _):
        store = client.app.state.broker.mcp_auth_code_store
        code = store.put(
            McpAuthCodeRecord(
                principal_id="sub-1",
                client_id=MCP_CLIENT_ID,
                redirect_uri=MCP_REDIRECT_URI,
                code_challenge="expected-challenge",
                client_name=None,
            )
        )
        resp: Any = client.post(
            "/v1/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": MCP_REDIRECT_URI,
                "client_id": MCP_CLIENT_ID,
                "code_verifier": "wrong-verifier",
            },
        )

    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_grant"


def _token_request(client: Any, code: str, **overrides: str) -> Any:
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": MCP_REDIRECT_URI,
        "client_id": MCP_CLIENT_ID,
        "code_verifier": MCP_VERIFIER,
    }
    data.update(overrides)
    return client.post("/v1/oauth/token", data=data)


def _bootstrap_code(client: Any) -> str:
    return client.app.state.broker.mcp_auth_code_store.put(
        McpAuthCodeRecord(
            principal_id="sub-1",
            client_id=MCP_CLIENT_ID,
            redirect_uri=MCP_REDIRECT_URI,
            code_challenge=MCP_CHALLENGE,
            client_name=None,
        )
    )


def test_token_redeems_valid_code_once(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())

    with app_client_factory() as (client, _):
        code = _bootstrap_code(client)
        first = _token_request(client, code)
        replay = _token_request(client, code)

    assert first.status_code == 200, first.text
    assert first.json()["access_token"].startswith("mcp_pat_")
    assert replay.status_code == 400
    assert replay.json() == {"error": "invalid_grant"}


@pytest.mark.parametrize(
    "mismatch",
    [
        {"client_id": "https://other.example/.well-known/cimd"},
        {"redirect_uri": "http://localhost:1/other"},
    ],
    ids=["client_id", "redirect_uri"],
)
def test_token_rejects_binding_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    mismatch: dict[str, str],
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())

    with app_client_factory() as (client, _):
        resp = _token_request(client, _bootstrap_code(client), **mismatch)

    assert resp.status_code == 400
    assert resp.json() == {"error": "invalid_grant"}


@pytest.mark.parametrize(
    ("override", "detail"),
    [
        (
            {"code": "unknown-code"},
            "authorization code is unknown, expired, or already redeemed",
        ),
        (
            {"client_id": "https://other.example/.well-known/cimd"},
            "client_id or redirect_uri differs from the authorization request",
        ),
        (
            {"redirect_uri": "http://localhost:1/other"},
            "client_id or redirect_uri differs from the authorization request",
        ),
        (
            {"code_verifier": "wrong-verifier-wrong-verifier-wrong-verifier-123"},
            "code_verifier does not match the code_challenge",
        ),
    ],
    ids=["unknown_code", "client_mismatch", "redirect_mismatch", "pkce_mismatch"],
)
def test_token_invalid_grant_is_logged_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    override: dict[str, str],
    detail: str,
) -> None:
    """Every invalid_grant answer logs its cause as detail with grant_type and client_id, never the code or verifier, and keeps the cause out of the response."""
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    # See test_token_refuses_redemption_when_shared_state_is_down.
    monkeypatch.setattr(mcp_oauth, "log", structlog.get_logger(mcp_oauth.__name__))

    with app_client_factory() as (client, _), capture_logs() as logs:
        code = _bootstrap_code(client)
        fields = {"code": code, **override}
        resp = _token_request(client, **fields)

    assert resp.status_code == 400
    assert resp.json() == {"error": "invalid_grant"}
    rejected = [e for e in logs if e["event"] == "mcp_oauth.token.rejected"]
    assert len(rejected) == 1
    assert rejected[0]["log_level"] == "info"
    assert rejected[0]["grant_type"] == "authorization_code"
    assert rejected[0]["client_id"] == override.get("client_id", MCP_CLIENT_ID)
    assert rejected[0]["reason"] == "invalid_grant"
    assert rejected[0]["detail"] == detail
    sent_verifier = override.get("code_verifier", MCP_VERIFIER)
    for secret in (code, override.get("code", code), sent_verifier):
        assert secret not in str(logs)


@pytest.mark.parametrize(
    "grant_type",
    [
        "refresh_token",
        "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "urn:ietf:params:oauth:grant-type:token-exchange",
    ],
)
def test_token_unsupported_grant_is_rfc6749_400_not_422(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    grant_type: str,
) -> None:
    """A grant the endpoint does not serve answers 400 unsupported_grant_type even when the grant's own fields are absent, and logs the rejection without secrets."""
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    # See test_token_refuses_redemption_when_shared_state_is_down.
    monkeypatch.setattr(mcp_oauth, "log", structlog.get_logger(mcp_oauth.__name__))

    with app_client_factory() as (client, _), capture_logs() as logs:
        resp = client.post(
            "/v1/oauth/token",
            data={
                "grant_type": grant_type,
                "client_id": MCP_CLIENT_ID,
                "assertion": "secret-assertion",
                "refresh_token": "secret-refresh",
            },
        )

    assert resp.status_code == 400
    assert resp.json() == {"error": "unsupported_grant_type"}
    rejected = [e for e in logs if e["event"] == "mcp_oauth.token.rejected"]
    assert len(rejected) == 1
    assert rejected[0]["log_level"] == "info"
    assert rejected[0]["grant_type"] == grant_type
    assert rejected[0]["client_id"] == MCP_CLIENT_ID
    assert rejected[0]["reason"] == "unsupported_grant_type"
    assert rejected[0]["detail"] == (
        "grant type is not supported; only authorization_code is"
    )
    assert "secret" not in str(logs)


JWT_BEARER = "urn:ietf:params:oauth:grant-type:jwt-bearer"
TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
UNVERIFIED_JWT_FIELDS = (
    "unverified_iss",
    "unverified_typ",
    "unverified_alg",
    "unverified_claims",
)


def _post_rejected_token(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    data: dict[str, str],
) -> tuple[Any, dict[str, Any], list[Any]]:
    """POST a token request the endpoint rejects; return the response, its one rejection log line and all captured logs."""
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    # See test_token_refuses_redemption_when_shared_state_is_down.
    monkeypatch.setattr(mcp_oauth, "log", structlog.get_logger(mcp_oauth.__name__))
    with app_client_factory() as (client, _), capture_logs() as logs:
        resp = client.post("/v1/oauth/token", data=data)
    rejected = [e for e in logs if e["event"] == "mcp_oauth.token.rejected"]
    assert len(rejected) == 1
    return resp, rejected[0], logs


def _unverified_jwt(claims: dict[str, Any]) -> str:
    return jwt.encode(
        claims,
        "arbitrary-hs256-key-of-sufficient-length-0123456789",
        algorithm="HS256",
        headers={"typ": "oauth-id-jag+jwt"},
    )


@pytest.mark.parametrize(
    ("grant_type", "field"),
    [(JWT_BEARER, "assertion"), (TOKEN_EXCHANGE, "subject_token")],
)
def test_token_assertion_grant_logs_unverified_issuer_without_values(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    grant_type: str,
    field: str,
) -> None:
    """A rejected assertion grant logs the issuer, header and claim names of its token, never a claim value or the token."""
    token = _unverified_jwt(
        {
            "iss": "https://idp.example.org",
            "sub": "secret-sub-value",
            "email": "secret@example.org",
            "aud": "https://mcp.example.org",
            "client_id": MCP_CLIENT_ID,
            "jti": "abc",
            "exp": 1,
            "iat": 1,
        }
    )
    resp, rejected, logs = _post_rejected_token(
        monkeypatch,
        app_client_factory,
        {"grant_type": grant_type, "client_id": MCP_CLIENT_ID, field: token},
    )

    assert resp.status_code == 400
    assert resp.json() == {"error": "unsupported_grant_type"}
    assert rejected["log_level"] == "info"
    assert rejected["unverified_iss"] == "https://idp.example.org"
    assert rejected["unverified_typ"] == "oauth-id-jag+jwt"
    assert rejected["unverified_alg"] == "HS256"
    assert rejected["unverified_claims"] == [
        "aud",
        "client_id",
        "email",
        "exp",
        "iat",
        "iss",
        "jti",
        "sub",
    ]
    assert "unverified_parse_error" not in rejected
    for secret in ("secret-sub-value", "secret@example.org", token):
        assert secret not in str(logs)


@pytest.mark.parametrize("grant_type", [JWT_BEARER, TOKEN_EXCHANGE])
@pytest.mark.parametrize(
    ("data", "parse_error"),
    [
        ({"assertion": "not-a-jwt", "subject_token": "not-a-jwt"}, "DecodeError"),
        ({}, "missing"),
    ],
)
def test_token_assertion_grant_unparseable_token_logs_parse_error(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    grant_type: str,
    data: dict[str, str],
    parse_error: str,
) -> None:
    resp, rejected, _ = _post_rejected_token(
        monkeypatch,
        app_client_factory,
        {"grant_type": grant_type, "client_id": MCP_CLIENT_ID, **data},
    )

    assert resp.status_code == 400
    assert resp.json() == {"error": "unsupported_grant_type"}
    assert rejected["unverified_parse_error"] == parse_error
    for field in UNVERIFIED_JWT_FIELDS:
        assert field not in rejected


def test_token_assertion_grant_caps_claim_names_and_issuer_length(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    claims = {f"claim_{i:03d}_" + "x" * 100: i for i in range(40)}
    claims["iss"] = "https://" + "a" * 400
    _, rejected, _ = _post_rejected_token(
        monkeypatch,
        app_client_factory,
        {"grant_type": JWT_BEARER, "assertion": _unverified_jwt(claims)},
    )

    assert rejected["unverified_iss"] == ("https://" + "a" * 400)[:256]
    names = rejected["unverified_claims"]
    assert len(names) == 32
    assert names == sorted(names)
    assert all(len(name) <= 64 for name in names)


@pytest.mark.parametrize(
    "data",
    [
        {"grant_type": "refresh_token", "refresh_token": "secret-refresh"},
        {"grant_type": "authorization_code"},
        {"grant_type": "authorization_code", "code": "c"},
    ],
)
def test_token_other_rejections_carry_no_unverified_fields(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    data: dict[str, str],
) -> None:
    data = {**data, "assertion": _unverified_jwt({"iss": "https://x.example.org"})}
    _, rejected, _ = _post_rejected_token(monkeypatch, app_client_factory, data)

    assert not [key for key in rejected if key.startswith("unverified_")]


def test_token_missing_grant_type_is_invalid_request(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())

    with app_client_factory() as (client, _):
        resp = client.post("/v1/oauth/token", data={"client_id": MCP_CLIENT_ID})

    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_request"
    assert "grant_type" in resp.json()["error_description"]


@pytest.mark.parametrize(
    "missing", ["code", "redirect_uri", "client_id", "code_verifier"]
)
def test_token_authorization_code_missing_field_is_invalid_request(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    missing: str,
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    monkeypatch.setattr(mcp_oauth, "log", structlog.get_logger(mcp_oauth.__name__))
    data = {
        "grant_type": "authorization_code",
        "code": "some-code",
        "redirect_uri": MCP_REDIRECT_URI,
        "client_id": MCP_CLIENT_ID,
        "code_verifier": MCP_VERIFIER,
    }
    del data[missing]

    with app_client_factory() as (client, _), capture_logs() as logs:
        resp = client.post("/v1/oauth/token", data=data)

    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_request"
    assert resp.json()["error_description"] == f"missing parameter: {missing}"
    rejected = [e for e in logs if e["event"] == "mcp_oauth.token.rejected"]
    assert len(rejected) == 1
    assert rejected[0]["reason"] == "invalid_request"
    assert rejected[0]["detail"] == f"missing parameter: {missing}"
    assert rejected[0]["grant_type"] == "authorization_code"
    assert "some-code" not in str(logs)
    assert MCP_VERIFIER not in str(logs)


def test_token_rejects_garbage_and_tampered_codes_identically(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())

    with app_client_factory() as (client, _):
        code = _bootstrap_code(client)
        middle = len(code) // 2
        flipped = "A" if code[middle] != "A" else "B"
        tampered = code[:middle] + flipped + code[middle + 1 :]
        responses = [_token_request(client, c) for c in ("never-issued", tampered)]

    assert [(r.status_code, r.json()) for r in responses] == [
        (400, {"error": "invalid_grant"})
    ] * 2


def test_token_code_issued_on_one_replica_redeems_on_another_once(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    shared_state_url: str,
) -> None:
    """Two app instances share only configuration and the store."""
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    monkeypatch.setenv("SHARED_STATE_URL", shared_state_url)

    with app_client_factory() as (replica_a, _):
        code = _bootstrap_code(replica_a)

    with app_client_factory() as (replica_b, _):
        first = _token_request(replica_b, code)
        replay = _token_request(replica_b, code)

    assert first.status_code == 200, first.text
    assert replay.status_code == 400
    assert replay.json() == {"error": "invalid_grant"}


def test_token_replay_on_issuing_replica_is_rejected_after_redeem_elsewhere(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    shared_state_url: str,
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    monkeypatch.setenv("SHARED_STATE_URL", shared_state_url)

    with app_client_factory() as (replica_a, _):
        code = _bootstrap_code(replica_a)
        with app_client_factory() as (replica_b, _):
            assert _token_request(replica_b, code).status_code == 200
        replay = _token_request(replica_a, code)

    assert replay.status_code == 400
    assert replay.json() == {"error": "invalid_grant"}


def test_token_refuses_redemption_when_shared_state_is_down(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    unreachable_shared_state_url: str,
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    monkeypatch.setenv("SHARED_STATE_URL", unreachable_shared_state_url)
    # The booted app configures structlog with cache_logger_on_first_use, which
    # would pin the module logger past capture_logs; use a throwaway one.
    monkeypatch.setattr(mcp_oauth, "log", structlog.get_logger(mcp_oauth.__name__))

    with app_client_factory() as (client, _):
        code = _bootstrap_code(client)
        with capture_logs() as logs:
            resp = _token_request(client, code)

    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_grant"
    assert "access_token" not in resp.json()
    assert any(
        entry["event"] == "mcp_oauth.token_refused_shared_state_unavailable"
        and entry["log_level"] == "error"
        for entry in logs
    )


def test_token_refuses_redemption_past_the_pat_mint_limit(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    """The bootstrap shares POST /v1/tokens's mint limit: a 429 in OAuth's error shape, with /v1's Retry-After, and no PAT."""
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    # See test_token_refuses_redemption_when_shared_state_is_down.
    monkeypatch.setattr(
        retry_after, "logger", structlog.get_logger(retry_after.__name__)
    )

    with app_client_factory() as (client, _):
        registry = client.app.state.broker.token_registry
        for _ in range(_MAX_MINTS_PER_HOUR):
            asyncio.run(registry.record_mint("sub-1"))
        code = _bootstrap_code(client)
        with capture_logs() as logs:
            resp = _token_request(client, code)
        replay = _token_request(client, code)
        stored = asyncio.run(registry.list_for_principal("sub-1"))

    assert resp.status_code == 429, resp.text
    retry_after_seconds = int(resp.headers["Retry-After"])
    assert 0 < retry_after_seconds <= 3600
    body = resp.json()
    assert body.keys() == {
        "error",
        "error_description",
        "retry_after_seconds",
        "retry_at",
    }
    assert body["error"] == "temporarily_unavailable"
    assert body["error_description"].startswith("Too many tokens minted")
    assert body["retry_after_seconds"] == retry_after_seconds
    assert stored == []
    assert any(
        entry["event"] == "rate_limit.exceeded"
        and entry["limiter"] == "pat_mint"
        and entry["subject"] == "sub-1"
        for entry in logs
    )
    # The code was redeemed before the limit was checked, so the client has
    # to restart the authorization flow once the window allows a mint.
    assert replay.status_code == 400
    assert replay.json() == {"error": "invalid_grant"}
