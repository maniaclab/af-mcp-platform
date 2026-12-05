"""A PAT caller and the keycloak-brokered identity provider, through a real aggregator (issue #601).

Keycloak's stored-brokered-token endpoint authenticates the caller's own
Keycloak session token. A PAT is not one, so the broker never sends it there:
a PAT caller is refused with a message that says why, and the gateway tools
say the link cannot be checked with a PAT instead of "not linked". Keycloak
is a MockTransport that records every request; the aggregator, the identity
middleware, the PAT registry, the OIDCProvider and the backend are real.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from broker_state_helpers import aggregator_inputs
from conftest import make_claims, run_aggregator_async, run_inprocess_server
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from mcp.shared.exceptions import MCPError

from af_mcp_broker.authorization import EntitlementPolicy
from af_mcp_broker.config import KeycloakBrokeredProviderConfig
from af_mcp_broker.credentials import CredentialCache, CredentialRegistry
from af_mcp_broker.credentials.errors import SESSION_REQUIRED_DETAIL
from af_mcp_broker.credentials.oidc import OIDCProvider
from af_mcp_broker.mcp.aggregator import build_aggregator
from af_mcp_broker.pat import mint_pat
from af_mcp_broker.service_registry import (
    LINK_IDENTITY_TOOL_NAME,
    LIST_IDENTITIES_TOOL_NAME,
    LIST_MCP_SERVERS_TOOL_NAME,
    ServiceRegistry,
    ServiceSpec,
)
from af_mcp_broker.service_status import SESSION_REQUIRED_LINK_DETAIL
from af_mcp_broker.token_registry import InMemoryTokenRegistryBackend, TokenRecord

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from fastmcp.utilities.tests import ASGIServer

SUBJECT = "user-123"
ALIAS = "atlas-oidc"


def _rucio_backend() -> FastMCP:
    mcp = FastMCP(name="rucio-backend")

    @mcp.tool
    def seen_authorization() -> str | None:
        """Return the Authorization header this backend received."""
        return get_http_headers(include={"authorization"}).get("authorization")

    @mcp.resource("docs://seen-authorization")
    def seen_authorization_resource() -> str:
        """Return the Authorization header this backend received."""
        return get_http_headers(include={"authorization"}).get("authorization", "")

    @mcp.resource("docs://seen-authorization/{label}")
    def seen_authorization_template(label: str) -> str:
        """Return the Authorization header this backend received, under *label*."""
        header = get_http_headers(include={"authorization"}).get("authorization", "")
        return f"{label}: {header}"

    @mcp.prompt
    def seen_authorization_prompt() -> str:
        """Return the Authorization header this backend received."""
        return get_http_headers(include={"authorization"}).get("authorization", "")

    return mcp


class _RecordingKeycloak:
    """Keycloak's brokered-token endpoint: answers every request with a stored IAM token and records it."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return httpx2.Response(
            200, json={"access_token": "iam-token", "expires_in": 3600}
        )

    def bearers(self) -> list[str]:
        return [r.headers["Authorization"] for r in self.requests]


@pytest.fixture
def keycloak() -> _RecordingKeycloak:
    return _RecordingKeycloak()


@pytest.fixture
def pat_backend() -> InMemoryTokenRegistryBackend:
    return InMemoryTokenRegistryBackend()


@pytest.fixture
async def server(
    settings: Any,
    keycloak: _RecordingKeycloak,
    pat_backend: InMemoryTokenRegistryBackend,
    static_principal_cache: Any,
    sig_key: Any,
    prime_jwks: Any,
) -> AsyncIterator[ASGIServer]:
    prime_jwks([sig_key.jwk])
    principal_cache, directory = static_principal_cache
    directory.groups_by_subject[SUBJECT] = ["atlas"]

    provider = OIDCProvider(
        settings=settings,
        cache=CredentialCache(),
        alias=ALIAS,
        targets=frozenset({"rucio"}),
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(keycloak.handle)),
    )
    credential_registry = CredentialRegistry()
    credential_registry.register("rucio", provider)

    async with run_inprocess_server(_rucio_backend(), path="/mcp") as backend_url:
        registry = ServiceRegistry()
        registry.register(
            ServiceSpec(
                name="rucio",
                prefix="rucio",
                url=backend_url,
                transport="http",
                required_permission="read_data",
                auth_type="bearer",
            )
        )
        policy = EntitlementPolicy(group_permissions={"atlas": ["read_data"]})
        mcp = build_aggregator(
            registry,
            settings,
            policy,
            credential_registry,
            **aggregator_inputs(
                identity_providers={ALIAS: provider},
                identity_provider_configs={
                    ALIAS: KeycloakBrokeredProviderConfig(
                        alias=ALIAS, display_name="ATLAS IAM", enables="Rucio"
                    )
                },
                target_to_alias={"rucio": ALIAS},
            ),
        )
        async with run_aggregator_async(
            mcp,
            settings=settings,
            principal_cache=principal_cache,
            pat_backend=pat_backend,
            policy=policy,
        ) as served:
            yield served


@pytest.fixture
async def pat(pat_backend: InMemoryTokenRegistryBackend) -> str:
    plaintext, lookup_id, secret_hash = mint_pat()
    now = time.time()
    await pat_backend.add(
        TokenRecord(
            lookup_id=lookup_id,
            principal_id=SUBJECT,
            secret_hash=secret_hash,
            name="agent",
            created_at=now,
            expires_at=now + 3600,
            revoked_at=None,
            last_used_at=None,
            permission_grant=None,
        )
    )
    return plaintext


@pytest.fixture
def jwt(sig_key: Any) -> str:
    return sig_key.sign(make_claims(sub=SUBJECT))


async def test_pat_tools_call_is_refused_without_contacting_keycloak(
    server: ASGIServer, pat: str, keycloak: _RecordingKeycloak
) -> None:
    async with server.client(headers={"Authorization": f"Bearer {pat}"}) as client:
        with pytest.raises(ToolError) as excinfo:
            await client.call_tool("rucio_seen_authorization", {})

    assert SESSION_REQUIRED_DETAIL in str(excinfo.value)
    assert "not linked" not in str(excinfo.value)
    assert keycloak.requests == []


async def test_jwt_tools_call_fetches_the_brokered_token_with_the_jwt(
    server: ASGIServer, jwt: str, keycloak: _RecordingKeycloak
) -> None:
    """The control for the PAT test above: the same service works for a JWT caller."""
    async with server.client(headers={"Authorization": f"Bearer {jwt}"}) as client:
        result = await client.call_tool("rucio_seen_authorization", {})

    assert result.data == "Bearer iam-token"
    assert keycloak.requests
    assert set(keycloak.bearers()) == {f"Bearer {jwt}"}


async def test_pat_after_jwt_is_not_served_the_jwt_sessions_token(
    server: ASGIServer, jwt: str, pat: str, keycloak: _RecordingKeycloak
) -> None:
    async with server.client(headers={"Authorization": f"Bearer {jwt}"}) as client:
        await client.call_tool("rucio_seen_authorization", {})

    async with server.client(headers={"Authorization": f"Bearer {pat}"}) as client:
        with pytest.raises(ToolError, match="personal access token"):
            await client.call_tool("rucio_seen_authorization", {})

    assert set(keycloak.bearers()) == {f"Bearer {jwt}"}


async def test_pat_list_identities_says_the_link_cannot_be_checked(
    server: ASGIServer, pat: str, keycloak: _RecordingKeycloak
) -> None:
    async with server.client(headers={"Authorization": f"Bearer {pat}"}) as client:
        result = await client.call_tool(LIST_IDENTITIES_TOOL_NAME, {})

    [row] = result.structured_content["identities"]
    assert row["id"] == ALIAS
    assert row["linked"] is None
    assert row["detail"] == SESSION_REQUIRED_LINK_DETAIL
    assert keycloak.requests == []


async def test_jwt_list_identities_reports_the_link(
    server: ASGIServer, jwt: str, keycloak: _RecordingKeycloak
) -> None:
    async with server.client(headers={"Authorization": f"Bearer {jwt}"}) as client:
        result = await client.call_tool(LIST_IDENTITIES_TOOL_NAME, {})

    [row] = result.structured_content["identities"]
    assert row["linked"] is True
    assert row["detail"] is None
    assert set(keycloak.bearers()) == {f"Bearer {jwt}"}


async def test_pat_link_identity_says_the_link_cannot_be_checked(
    server: ASGIServer, pat: str, keycloak: _RecordingKeycloak
) -> None:
    async with server.client(headers={"Authorization": f"Bearer {pat}"}) as client:
        result = await client.call_tool(LINK_IDENTITY_TOOL_NAME, {"provider": ALIAS})

    assert result.structured_content["already_linked"] is None
    assert result.structured_content["detail"] == SESSION_REQUIRED_LINK_DETAIL
    assert keycloak.requests == []


async def test_pat_list_mcp_servers_says_the_link_cannot_be_checked(
    server: ASGIServer, pat: str, keycloak: _RecordingKeycloak
) -> None:
    async with server.client(headers={"Authorization": f"Bearer {pat}"}) as client:
        result = await client.call_tool(LIST_MCP_SERVERS_TOOL_NAME, {})

    [row] = [s for s in result.structured_content["servers"] if s["name"] == "rucio"]
    assert row["link_state"] == "session_required"
    assert row["status_detail"] == SESSION_REQUIRED_LINK_DETAIL
    assert keycloak.requests == []


async def test_pat_tools_list_skips_the_service_without_contacting_keycloak(
    server: ASGIServer, pat: str, keycloak: _RecordingKeycloak
) -> None:
    async with server.client(headers={"Authorization": f"Bearer {pat}"}) as client:
        tools = await client.list_tools()

    assert not [t for t in tools if t.name.startswith("rucio_")]
    assert keycloak.requests == []


async def test_pat_resource_and_prompt_listing_skips_the_service_without_contacting_keycloak(
    server: ASGIServer, pat: str, keycloak: _RecordingKeycloak
) -> None:
    """resources/list and prompts/list take the same link check as tools/list (#600 with #601)."""
    async with server.client(headers={"Authorization": f"Bearer {pat}"}) as client:
        resources = await client.list_resources()
        prompts = await client.list_prompts()

    assert not [r for r in resources if str(r.uri).startswith("docs://rucio/")]
    assert not [p for p in prompts if p.name.startswith("rucio_")]
    assert keycloak.requests == []


async def test_pat_resource_read_and_prompt_get_never_reach_keycloak(
    server: ASGIServer, pat: str, keycloak: _RecordingKeycloak
) -> None:
    """A PAT caller's resources/read and prompts/get of a keycloak-brokered service are refused, and the PAT is never sent to Keycloak (#600 with #601)."""
    async with server.client(headers={"Authorization": f"Bearer {pat}"}) as client:
        with pytest.raises(MCPError):
            await client.read_resource("docs://rucio/seen-authorization")
        with pytest.raises(MCPError):
            await client.get_prompt("rucio_seen_authorization_prompt")

    assert keycloak.requests == []


async def test_jwt_resource_read_and_prompt_get_send_the_brokered_token(
    server: ASGIServer, jwt: str, keycloak: _RecordingKeycloak
) -> None:
    """The control for the PAT test above: a JWT caller reads the same resource and prompt with the brokered token."""
    async with server.client(headers={"Authorization": f"Bearer {jwt}"}) as client:
        listed = {str(r.uri) for r in await client.list_resources()}
        [contents] = await client.read_resource("docs://rucio/seen-authorization")
        prompt = await client.get_prompt("rucio_seen_authorization_prompt")

    assert "docs://rucio/seen-authorization" in listed
    assert contents.text == "Bearer iam-token"
    assert prompt.messages[0].content.text == "Bearer iam-token"
    assert set(keycloak.bearers()) == {f"Bearer {jwt}"}


class _RucioListing:
    """What one caller's tools/list, resources/list, resources/templates/list and prompts/list show of the keycloak-brokered service."""

    def __init__(
        self,
        tools: list[str],
        resources: list[str],
        templates: list[str],
        prompts: list[str],
    ) -> None:
        self.tools = tools
        self.resources = resources
        self.templates = templates
        self.prompts = prompts

    def is_empty(self) -> bool:
        return not (self.tools or self.resources or self.templates or self.prompts)

    def is_full(self) -> bool:
        return bool(self.tools and self.resources and self.templates and self.prompts)


async def _list_rucio(server: ASGIServer, bearer: str) -> _RucioListing:
    async with server.client(headers={"Authorization": f"Bearer {bearer}"}) as client:
        tools = await client.list_tools()
        resources = await client.list_resources()
        templates = await client.list_resource_templates()
        prompts = await client.list_prompts()
    return _RucioListing(
        tools=[t.name for t in tools if t.name.startswith("rucio_")],
        resources=[
            str(r.uri) for r in resources if str(r.uri).startswith("docs://rucio/")
        ],
        templates=[
            t.uri_template
            for t in templates
            if t.uri_template.startswith("docs://rucio/")
        ],
        prompts=[p.name for p in prompts if p.name.startswith("rucio_")],
    )


async def test_jwt_listing_after_pat_listing_is_not_served_the_pats_failure(
    server: ASGIServer, pat: str, jwt: str, keycloak: _RecordingKeycloak
) -> None:
    """A PAT caller's session_required listing failure is not replayed to the same user's JWT session within the cache lifetime (#621)."""
    assert (await _list_rucio(server, pat)).is_empty()

    listing = await _list_rucio(server, jwt)

    assert listing.is_full(), vars(listing)
    assert set(keycloak.bearers()) == {f"Bearer {jwt}"}


async def test_pat_listing_after_jwt_listing_is_not_served_the_jwts_listing(
    server: ASGIServer, pat: str, jwt: str, keycloak: _RecordingKeycloak
) -> None:
    """The reverse of the test above: a JWT session's listing is not replayed to the same user's PAT within the cache lifetime (#621)."""
    assert (await _list_rucio(server, jwt)).is_full()

    listing = await _list_rucio(server, pat)

    assert listing.is_empty(), vars(listing)
    assert set(keycloak.bearers()) == {f"Bearer {jwt}"}
