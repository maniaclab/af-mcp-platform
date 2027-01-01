"""Tests for MCP OAuth discovery + PAT bootstrap (issue #140).

Covers the ground rules laid out for this issue:

* both protected-resource metadata paths return valid metadata naming the
  broker as the authorization server
* the authorization-server metadata advertises CIMD support
* an unauthenticated /mcp request returns 401 carrying a WWW-Authenticate
  whose resource_metadata pointer actually resolves
* a full authorize -> portal consent -> token round trip yields a working
  permission PAT that authenticates against /mcp with exactly the approved
  permissions
* that PAT appears in GET /v1/tokens with a sensible name and its client
* a PAT from bootstrap is still rejected on /v1
* the consent ticket is single use, expires, and binds whoever approves it
* a denial, the allowlist, and a permission the user does not hold are
  refused without a code
* revoking an app revokes its PATs
* PKCE and the code's client binding are validated
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, urlparse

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
from af_mcp_broker.oauth_state import generate_pkce_pair
from af_mcp_broker.token_registry import _MAX_MINTS_PER_HOUR

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from conftest import RsaKey

JWKS_URI = "https://keycloak.test/realms/connect/protocol/openid-connect/certs"
BROKER_ORIGIN = "https://mcp.af.example.org"
PORTAL_ORIGIN = "https://mcp-portal.af.example.org"
MCP_CLIENT_ID = "https://93.184.216.34/.well-known/oauth-client"
MCP_REDIRECT_URI = "http://localhost:54321/callback"
MCP_VERIFIER, MCP_CHALLENGE = generate_pkce_pair()
SUBJECT = "kc-sub-abc123"


def _cimd_http_client(cimd_doc: dict[str, Any]) -> httpx2.AsyncClient:
    """An outbound client serving the MCP client's CIMD document at ``MCP_CLIENT_ID`` and 404 for anything else (startup JWKS priming included)."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if str(request.url) == MCP_CLIENT_ID:
            return httpx2.Response(200, json=cimd_doc)
        return httpx2.Response(404)

    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


def _serve_cimd(
    monkeypatch: pytest.MonkeyPatch, cimd_doc: dict[str, Any] | None = None
) -> None:
    client = _cimd_http_client(cimd_doc or _cimd_doc())
    monkeypatch.setattr("af_mcp_broker.app.build_http_client", lambda _stack: client)


def _configure_env(monkeypatch: pytest.MonkeyPatch, fernet_key: str) -> None:
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("BROKER_STATE_KEY", fernet_key)
    monkeypatch.setenv("BROKER_PUBLIC_ORIGIN", BROKER_ORIGIN)
    monkeypatch.setenv("PORTAL_URL", PORTAL_ORIGIN)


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


def _authorize_params(**overrides: str) -> dict[str, str]:
    params = {
        "response_type": "code",
        "client_id": MCP_CLIENT_ID,
        "redirect_uri": MCP_REDIRECT_URI,
        "state": "client-state-1",
        "code_challenge": MCP_CHALLENGE,
        "code_challenge_method": "S256",
    }
    params.update(overrides)
    return params


def _authorize(client: Any, **overrides: str) -> Any:
    return client.get(
        "/v1/oauth/authorize",
        params=_authorize_params(**overrides),
        follow_redirects=False,
    )


def _ticket_from(authorize_resp: Any) -> str:
    assert authorize_resp.status_code == 302, authorize_resp.text
    location = authorize_resp.headers["location"]
    assert location.startswith(f"{PORTAL_ORIGIN}/authorize/?ticket=")
    return parse_qs(urlparse(location).query)["ticket"][0]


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
    the portal's consent page, not 401 "Not authenticated".
    """

    _configure_env(monkeypatch, Fernet.generate_key().decode())
    _serve_cimd(monkeypatch)

    with app_client_factory() as (client, _state):
        client.app.dependency_overrides.pop(keycloak_dependency, None)
        resp = _authorize(client)

    assert _ticket_from(resp)


def test_authorize_mints_nothing_and_sends_the_browser_to_consent(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    _serve_cimd(monkeypatch)

    with app_client_factory() as (client, _):
        resp = _authorize(client)
        stored = asyncio.run(
            client.app.state.broker.token_registry.list_for_principal(SUBJECT)
        )

    ticket = _ticket_from(resp)
    assert "code=" not in resp.headers["location"]
    # The ticket is opaque: nothing about the client is readable in the URL.
    assert "93.184.216.34" not in ticket
    assert stored == []


def test_authorize_without_a_state_key_is_503(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    monkeypatch.setenv("BROKER_PUBLIC_ORIGIN", BROKER_ORIGIN)
    _serve_cimd(monkeypatch)

    with app_client_factory() as (client, _):
        resp = _authorize(client)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "MCP OAuth bootstrap is not configured"


def test_the_keycloak_login_callback_route_is_gone(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())

    with app_client_factory() as (client, _):
        resp = client.get(
            "/v1/oauth/keycloak-login/callback",
            params={"code": "c", "state": "s"},
        )

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# The allowlist and the per-host limit
# ---------------------------------------------------------------------------


def test_authorize_refuses_an_unlisted_client_before_fetching_it(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    monkeypatch.setenv(
        "MCP_OAUTH_ALLOWED_CLIENT_IDS",
        json.dumps(["https://claude.ai/oauth/claude-code-client-metadata"]),
    )
    fetched: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        fetched.append(str(request.url))
        return httpx2.Response(200, json=_cimd_doc())

    outbound = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    monkeypatch.setattr("af_mcp_broker.app.build_http_client", lambda _stack: outbound)

    with app_client_factory() as (client, _):
        fetched.clear()
        resp = _authorize(client)

    assert resp.status_code == 400
    assert resp.json()["detail"] == "client_id is not allowed on this deployment"
    assert MCP_CLIENT_ID not in fetched


def test_authorize_accepts_a_listed_client(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    monkeypatch.setenv("MCP_OAUTH_ALLOWED_CLIENT_IDS", json.dumps([MCP_CLIENT_ID]))
    _serve_cimd(monkeypatch)

    with app_client_factory() as (client, _):
        assert _ticket_from(_authorize(client))


def test_authorize_past_the_per_host_limit_is_429(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    _serve_cimd(monkeypatch)

    with app_client_factory() as (client, _):
        statuses = [_authorize(client).status_code for _ in range(61)]

    assert statuses[:60] == [302] * 60
    assert statuses[60] == 429


# ---------------------------------------------------------------------------
# Full authorize -> consent -> token round trip
# ---------------------------------------------------------------------------


def _mcp_post(client: Any, pat: str, method: str, params: dict[str, Any]) -> Any:
    return client.post(
        "/mcp/",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {pat}",
        },
    )


def _rpc_result(resp: Any) -> dict[str, Any]:
    """Return the JSON-RPC result of a streamable-HTTP response, JSON or SSE."""
    assert resp.status_code == 200, resp.text
    if resp.headers["content-type"].startswith("text/event-stream"):
        data = [
            line.removeprefix("data:").strip()
            for line in resp.text.splitlines()
            if line.startswith("data:")
        ]
        return json.loads(data[-1])["result"]
    return resp.json()["result"]


@pytest.fixture
def consent_client(
    monkeypatch: pytest.MonkeyPatch,
    app_client_factory: Callable[..., Any],
    static_principal_cache: tuple[Any, Any],
    make_principal: Callable[..., Any],
    sig_key: RsaKey,
    prime_jwks: Callable[[list[dict[str, Any]]], None],
) -> Any:
    """Yield ``(client, state)`` with the bootstrap configured and the caller set to ``SUBJECT`` in the atlas group, whose PATs resolve through the static directory."""
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    # A real Keycloak JWKS, so the check that a PAT is refused on /v1 reaches
    # the token validation rather than a JWKS fetch failure.
    prime_jwks([sig_key.jwk])
    _serve_cimd(monkeypatch)
    cache, directory = static_principal_cache
    directory.groups_by_subject[SUBJECT] = ["atlas"]
    # The lifespan hands the principal cache to /mcp's AsgiAuthMiddleware, which
    # resolves a PAT's authority through it.
    monkeypatch.setattr(
        "af_mcp_broker.app.build_principal_cache",
        lambda *_args, **_kwargs: cache,
    )
    with app_client_factory() as (client, state):
        state["principal"] = make_principal(subject=SUBJECT, groups=["atlas"])
        yield client, state


def _approve(client: Any, ticket: str, **overrides: Any) -> Any:
    body: dict[str, Any] = {
        "ticket": ticket,
        "decision": "approve",
        "permissions": ["read_data"],
        "expires_in_days": 7,
    }
    body.update(overrides)
    return client.post("/v1/oauth/consent", json=body)


def _code_from(redirect_url: str) -> str:
    assert redirect_url.startswith(f"{MCP_REDIRECT_URI}?")
    query = parse_qs(urlparse(redirect_url).query)
    assert query["state"] == ["client-state-1"]
    return query["code"][0]


def test_full_bootstrap_round_trip_yields_a_permission_pat(consent_client) -> None:
    client, _ = consent_client

    ticket = _ticket_from(_authorize(client))

    shown = client.get("/v1/oauth/consent", params={"ticket": ticket})
    assert shown.status_code == 200, shown.text
    screen = shown.json()
    assert screen["client_id"] == MCP_CLIENT_ID
    assert screen["client_id_host"] == "93.184.216.34"
    assert screen["client_name"] == "Test MCP Client"
    assert screen["redirect_uri"] == MCP_REDIRECT_URI
    assert screen["redirect_host"] == "localhost"
    assert screen["redirect_is_loopback"] is True
    assert screen["redirect_host_matches_client"] is False
    assert screen["previous_approval"] is None
    assert screen["default_expires_in_days"] == 90
    assert screen["max_expires_in_days"] == 90
    assert screen["expires_at"].endswith("Z")
    assert screen["default_token_name"] == "Test MCP Client"
    offered = {g["permission"] for g in screen["available_permissions"]}
    assert {"read_data", "submit_jobs"} <= offered
    assert set(screen["available_permissions"][0]) == {
        "permission",
        "targets",
        "action_types",
    }

    decided = _approve(client, ticket)
    assert decided.status_code == 200, decided.text
    code = _code_from(decided.json()["redirect_url"])

    token_resp = _token_request(client, code)
    assert token_resp.status_code == 200, token_resp.text
    token_body = token_resp.json()
    assert token_body["token_type"] == "Bearer"
    assert token_body["expires_in"] == 7 * 86400
    pat = token_body["access_token"]
    assert pat.startswith("mcp_pat_")

    # The PAT carries exactly the approved grant on /mcp: the user's atlas
    # group grants much more, the PAT only read_data.
    whoami = _rpc_result(
        _mcp_post(client, pat, "tools/call", {"name": "af_whoami", "arguments": {}})
    )
    assert whoami["structuredContent"]["permissions"] == ["read_data"]

    [row] = client.get("/v1/tokens").json()
    assert row["name"] == "Test MCP Client"
    assert row["client_id"] == MCP_CLIENT_ID
    assert row["permission_grant"] == ["read_data"]

    [app_row] = client.get("/v1/oauth/authorizations").json()["authorizations"]
    assert app_row["client_id"] == MCP_CLIENT_ID
    assert app_row["permissions"] == ["read_data"]
    assert app_row["expires_in_days"] == 7
    assert app_row["live_token_count"] == 1

    # A repeat shows the stored approval to pre-fill the form.
    again = client.get(
        "/v1/oauth/consent", params={"ticket": _ticket_from(_authorize(client))}
    ).json()
    assert again["previous_approval"]["permissions"] == ["read_data"]
    assert again["previous_approval"]["expires_in_days"] == 7

    # A PAT minted via bootstrap is still rejected on /v1.
    app.dependency_overrides.pop(keycloak_dependency, None)
    v1_resp = client.get("/v1/tokens", headers={"Authorization": f"Bearer {pat}"})
    assert v1_resp.status_code == 401, v1_resp.text


def test_deny_returns_access_denied_and_mints_nothing(consent_client) -> None:
    client, _ = consent_client
    ticket = _ticket_from(_authorize(client))

    decided = client.post(
        "/v1/oauth/consent", json={"ticket": ticket, "decision": "deny"}
    )

    assert decided.status_code == 200, decided.text
    query = parse_qs(urlparse(decided.json()["redirect_url"]).query)
    assert query == {"error": ["access_denied"], "state": ["client-state-1"]}
    assert client.get("/v1/oauth/authorizations").json() == {"authorizations": []}
    # The ticket is consumed by a denial too.
    assert _approve(client, ticket).status_code == 400


def test_a_replayed_ticket_is_refused(consent_client) -> None:
    client, _ = consent_client
    ticket = _ticket_from(_authorize(client))
    assert _approve(client, ticket).status_code == 200

    replay = _approve(client, ticket)
    shown = client.get("/v1/oauth/consent", params={"ticket": ticket})

    assert replay.status_code == 400
    assert replay.json()["detail"] == "consent ticket was already used"
    assert shown.status_code == 400
    assert shown.json()["detail"] == "consent ticket was already used"


def test_an_expired_ticket_is_refused(
    consent_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = consent_client
    ticket = _ticket_from(_authorize(client))
    # Every replica's ticket store reads the same wall clock; move it past
    # the ticket's ten minutes.
    later = time.time() + 601
    monkeypatch.setattr(
        client.app.state.broker.consent_ticket_store, "_clock", lambda: later
    )

    shown = client.get("/v1/oauth/consent", params={"ticket": ticket})
    decided = _approve(client, ticket)

    for resp in (shown, decided):
        assert resp.status_code == 400
        assert resp.json()["detail"] == "consent ticket is invalid or expired"


def test_a_garbage_ticket_is_refused(consent_client) -> None:
    client, _ = consent_client

    resp = client.get("/v1/oauth/consent", params={"ticket": "not-a-ticket"})

    assert resp.status_code == 400
    assert resp.json()["detail"] == "consent ticket is invalid or expired"


def test_the_approver_not_the_link_author_owns_the_pat(
    consent_client, make_principal: Callable[..., Any]
) -> None:
    """The ticket names nobody: whoever's JWT approves it gets the code, scoped to their own permissions."""
    client, state = consent_client
    ticket = _ticket_from(_authorize(client))
    state["principal"] = make_principal(subject="kc-sub-other", groups=["escape"])

    code = _code_from(_approve(client, ticket).json()["redirect_url"])
    assert _token_request(client, code).status_code == 200

    registry = client.app.state.broker.token_registry
    [record] = asyncio.run(registry.list_for_principal("kc-sub-other"))
    assert record.client_id == MCP_CLIENT_ID
    assert asyncio.run(registry.list_for_principal(SUBJECT)) == []


def test_a_permission_not_held_is_refused_and_the_ticket_stays_open(
    consent_client,
) -> None:
    client, _ = consent_client
    ticket = _ticket_from(_authorize(client))

    refused = _approve(client, ticket, permissions=["read_data", "admin"])
    empty = _approve(client, ticket, permissions=[])
    too_long = _approve(client, ticket, expires_in_days=91)
    accepted = _approve(client, ticket)

    assert refused.status_code == 400
    assert refused.json()["detail"] == (
        "Cannot grant permissions you don't currently hold: admin"
    )
    assert empty.status_code == 400
    assert too_long.status_code == 400
    assert accepted.status_code == 200


def test_the_chosen_token_name_and_note_reach_the_minted_pat(consent_client) -> None:
    client, _ = consent_client
    ticket = _ticket_from(_authorize(client))

    decided = _approve(
        client, ticket, name=" laptop session ", note="analysis in ~/work/zee"
    )
    assert decided.status_code == 200, decided.text
    code = _code_from(decided.json()["redirect_url"])
    assert _token_request(client, code).status_code == 200

    [row] = client.get("/v1/tokens").json()
    assert row["name"] == "laptop session"
    assert row["note"] == "analysis in ~/work/zee"


def test_without_a_name_or_note_the_pat_keeps_the_defaults(consent_client) -> None:
    client, _ = consent_client
    code = _code_from(
        _approve(client, _ticket_from(_authorize(client))).json()["redirect_url"]
    )
    assert _token_request(client, code).status_code == 200

    [row] = client.get("/v1/tokens").json()
    assert row["name"] == "Test MCP Client"
    assert row["note"] == "Created automatically when you connected an MCP client."


def test_a_taken_name_is_a_conflict_at_consent_and_the_ticket_stays_open(
    consent_client,
) -> None:
    client, _ = consent_client
    minted = client.post("/v1/tokens", json={"name": "Laptop Session"})
    assert minted.status_code == 200, minted.text
    ticket = _ticket_from(_authorize(client))

    conflict = _approve(client, ticket, name="laptop session")
    accepted = _approve(client, ticket, name="desktop session")

    assert conflict.status_code == 409
    assert conflict.json()["detail"] == (
        "Token name 'laptop session' is already in use."
    )
    assert accepted.status_code == 200, accepted.text


def test_the_default_name_is_not_offered_when_a_live_pat_holds_it(
    consent_client,
) -> None:
    client, _ = consent_client
    first = _code_from(
        _approve(client, _ticket_from(_authorize(client))).json()["redirect_url"]
    )
    assert _token_request(client, first).status_code == 200

    screen = client.get(
        "/v1/oauth/consent", params={"ticket": _ticket_from(_authorize(client))}
    ).json()

    assert screen["default_token_name"] is None


@pytest.mark.parametrize(
    ("field", "length"), [("name", 201), ("note", 257)], ids=["name", "note"]
)
def test_a_name_or_note_longer_than_post_tokens_allows_is_refused(
    consent_client, field: str, length: int
) -> None:
    client, _ = consent_client
    ticket = _ticket_from(_authorize(client))

    too_long = _approve(client, ticket, **{field: "x" * length})
    rejected_by_tokens = client.post("/v1/tokens", json={field: "x" * length})
    accepted = _approve(client, ticket, **{field: "x" * (length - 1)})

    assert too_long.status_code == 422
    assert rejected_by_tokens.status_code == 422
    assert accepted.status_code == 200, accepted.text


def test_a_denial_ignores_the_name_and_note(consent_client) -> None:
    client, _ = consent_client
    minted = client.post("/v1/tokens", json={"name": "laptop session"})
    assert minted.status_code == 200, minted.text
    ticket = _ticket_from(_authorize(client))

    decided = client.post(
        "/v1/oauth/consent",
        json={
            "ticket": ticket,
            "decision": "deny",
            "name": "laptop session",
            "note": "unused",
        },
    )

    assert decided.status_code == 200, decided.text
    query = parse_qs(urlparse(decided.json()["redirect_url"]).query)
    assert query["error"] == ["access_denied"]
    assert [row["name"] for row in client.get("/v1/tokens").json()] == [
        "laptop session"
    ]


def test_a_client_dropped_from_the_allowlist_is_refused_at_consent(
    consent_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = consent_client
    ticket = _ticket_from(_authorize(client))
    settings = client.app.state.broker.settings
    monkeypatch.setattr(
        settings, "mcp_oauth_allowed_client_ids", ["https://other.example/meta.json"]
    )

    shown = client.get("/v1/oauth/consent", params={"ticket": ticket})
    decided = _approve(client, ticket)

    for resp in (shown, decided):
        assert resp.status_code == 400
        assert resp.json()["detail"] == "client_id is not allowed on this deployment"


def test_revoking_an_app_revokes_its_pats(consent_client) -> None:
    client, _ = consent_client
    pats = []
    for _ in range(2):
        code = _code_from(
            _approve(client, _ticket_from(_authorize(client))).json()["redirect_url"]
        )
        pats.append(_token_request(client, code).json()["access_token"])

    revoked = client.delete(f"/v1/oauth/authorizations/{quote(MCP_CLIENT_ID, safe='')}")
    again = client.delete(f"/v1/oauth/authorizations/{quote(MCP_CLIENT_ID, safe='')}")

    assert revoked.status_code == 200, revoked.text
    assert revoked.json() == {"client_id": MCP_CLIENT_ID, "revoked_token_count": 2}
    assert again.status_code == 404
    assert client.get("/v1/oauth/authorizations").json() == {"authorizations": []}
    for pat in pats:
        resp = _mcp_post(client, pat, "tools/list", {})
        assert resp.status_code == 401, resp.text


# ---------------------------------------------------------------------------
# PKCE and redirect_uri validation at authorize
# ---------------------------------------------------------------------------


def test_authorize_rejects_unregistered_redirect_uri(
    monkeypatch: pytest.MonkeyPatch, app_client_factory: Callable[..., Any]
) -> None:
    _configure_env(monkeypatch, Fernet.generate_key().decode())
    _serve_cimd(monkeypatch)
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
    _serve_cimd(monkeypatch)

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
                permissions=frozenset({"read_data"}),
                expires_in_days=30,
                token_name=None,
                token_note=None,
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
            permissions=frozenset({"read_data"}),
            expires_in_days=30,
            token_name=None,
            token_note=None,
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
