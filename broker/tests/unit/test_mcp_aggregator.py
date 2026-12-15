from __future__ import annotations

import asyncio
import inspect
import time
from typing import Any, Self
from unittest.mock import AsyncMock

import httpx2
import pytest
import structlog
from broker_state_helpers import aggregator_inputs
from fastmcp import FastMCP
from fastmcp.client import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import McpError, ToolError
from fastmcp.server.providers.proxy import (
    ProxyTool,
    default_proxy_log_handler,
    default_proxy_progress_handler,
)
from mcp.types import INTERNAL_ERROR, METHOD_NOT_FOUND, REQUEST_TIMEOUT
from mcp.types import Prompt as McpPrompt
from mcp.types import Resource as McpResource
from mcp.types import ResourceTemplate as McpResourceTemplate
from mcp.types import Tool as McpTool
from mcp_aggregator_support import (
    _OPEN_POLICY,
    _build_namespaced_aggregator,
    _CountingListClient,
    _FakeProvider,
    _make_issuer,
    _patch_context,
    _spec,
    _tool,
)

from af_mcp_broker import metrics
from af_mcp_broker.authorization import EntitlementPolicy
from af_mcp_broker.backend_client import (
    classify_failure,
    resolve_list_time_credential,
    unauthorized_raising_httpx_client_factory,
)
from af_mcp_broker.backend_errors import (
    ACTION_LINK,
    ACTION_RELINK,
    ActionRequiredError,
    NotEntitledForListingError,
    NotLinkedForListingError,
)
from af_mcp_broker.config import BrokerIssuedProviderConfig
from af_mcp_broker.credentials import (
    CredentialKind,
    CredentialRegistry,
    IssuedCredential,
)
from af_mcp_broker.credentials.errors import (
    CredentialNotFoundError,
    CredentialServiceError,
    NeedsUnlockError,
)
from af_mcp_broker.logging import bind_new_request_id
from af_mcp_broker.mcp import aggregator
from af_mcp_broker.mcp.aggregator import (
    _make_client_factory,
    _require_linked,
    build_aggregator,
)
from af_mcp_broker.mcp.middleware.authorization_mw import (
    COMPONENT_OWNERS_STATE,
    AuthorizationMiddleware,
)
from af_mcp_broker.mcp.middleware.entitlement_mw import EntitlementMiddleware
from af_mcp_broker.mcp.middleware.identity_mw import IdentityMiddleware
from af_mcp_broker.service_registry import (
    LIST_IDENTITIES_TOOL_NAME,
    LIST_MCP_SERVERS_TOOL_NAME,
    WHOAMI_TOOL_NAME,
    ServiceRegistry,
    ToolRouting,
)
from af_mcp_broker.service_status import EXPIRED_DETAIL, RELINK_DETAIL


def _mcp_error(code: int, message: str) -> McpError:
    """Build an ``McpError`` from a status code and message.

    mcp SDK v2's ``MCPError.__init__(self, code, message, data=None)``
    drops the v1 ``ErrorData`` wrapper. Isolating the construction here
    meant the SDK v2 migration only ever had to touch this one function,
    not every call site below.
    """
    return McpError(code, message)


@pytest.mark.parametrize(
    "name",
    [
        "shared_state",
        "usage_store",
        "lint_observations",
        "metering",
        "identity_providers",
        "identity_provider_configs",
        "target_to_alias",
    ],
)
def test_build_aggregator_requires_every_collaborator(name: str) -> None:
    """A silent default would reintroduce the misconfiguration footgun of an
    aggregator that reports nothing: each input is a required keyword."""
    parameter = inspect.signature(build_aggregator).parameters[name]

    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


def test_build_aggregator_returns_fastmcp(settings: Any) -> None:
    mcp = build_aggregator(
        ServiceRegistry(),
        settings,
        EntitlementPolicy(),
        CredentialRegistry(),
        **aggregator_inputs(),
    )
    assert isinstance(mcp, FastMCP)


def test_build_aggregator_wires_identity_before_entitlement_before_authorization(
    settings: Any,
) -> None:
    """First-registered middleware runs outermost -- identity must extract
    the Principal before entitlement filtering reads it, and authorization
    (which gates credential minting) must run after both. FastMCP itself
    prepends its own DereferenceRefsMiddleware, so assert relative order
    between ours rather than absolute list positions."""
    mcp = build_aggregator(
        ServiceRegistry(),
        settings,
        EntitlementPolicy(),
        CredentialRegistry(),
        **aggregator_inputs(),
    )
    identity_index = next(
        i for i, mw in enumerate(mcp.middleware) if isinstance(mw, IdentityMiddleware)
    )
    entitlement_index = next(
        i
        for i, mw in enumerate(mcp.middleware)
        if isinstance(mw, EntitlementMiddleware)
    )
    authorization_index = next(
        i
        for i, mw in enumerate(mcp.middleware)
        if isinstance(mw, AuthorizationMiddleware)
    )
    assert identity_index < entitlement_index < authorization_index


def test_build_aggregator_composes_model_facing_instructions(settings: Any) -> None:
    """Dual enforcement (re-review finding 6): the built FastMCP instance
    carries non-empty model-facing instructions -- the platform preamble plus
    the names of the services with an agent_policy (issue #651)."""
    registry = ServiceRegistry()
    registry.register(
        _spec(name="widgets", prefix="widgets", agent_policy="Widgets are read-only.")
    )
    mcp = build_aggregator(
        registry,
        settings,
        EntitlementPolicy(),
        CredentialRegistry(),
        **aggregator_inputs(),
    )
    assert mcp.instructions
    # deny-is-policy guidance from the preamble
    assert "retry" in mcp.instructions.lower()
    # the service is named; its policy is served by af_list_mcp_servers
    assert "Services with an agent_policy: widgets." in mcp.instructions
    assert "Widgets are read-only." not in mcp.instructions


# _register_services() re-adds mcp.local_provider (which the af_* diagnostic
# tools live on -- see mcp/diagnostics.py) right after clearing mcp.providers,
# so every count below is "one backend provider per registered backend" PLUS
# that one constant local-provider entry.
_LOCAL_PROVIDER_COUNT = 1


def test_build_aggregator_registers_one_provider_per_backend(settings: Any) -> None:
    registry = ServiceRegistry()
    registry.register(_spec(name="a", prefix="a"))
    registry.register(_spec(name="b", prefix="b"))

    mcp = build_aggregator(
        registry,
        settings,
        EntitlementPolicy(),
        CredentialRegistry(),
        **aggregator_inputs(),
    )

    assert len(mcp.providers) == 2 + _LOCAL_PROVIDER_COUNT


async def test_local_provider_tools_are_reachable_after_build(settings: Any) -> None:
    """_register_services() clears mcp.providers wholesale (see its
    docstring), which would silently drop mcp.local_provider -- and with it
    every af_* diagnostic tool (mcp/diagnostics.py) -- from dispatch if it
    weren't re-added. af_whoami is a stand-in for "any locally-registered
    tool stays reachable."""
    mcp = build_aggregator(
        ServiceRegistry(),
        settings,
        EntitlementPolicy(),
        CredentialRegistry(),
        **aggregator_inputs(),
    )

    tools = await mcp._list_tools()

    assert WHOAMI_TOOL_NAME in {t.name for t in tools}


def test_client_factory_builds_streamable_http_transport(settings: Any) -> None:
    # auth_type="none" keeps this test focused on transport selection alone.
    spec = _spec(url="http://example.invalid/mcp", auth_type="none")
    factory = _make_client_factory(spec, CredentialRegistry(), settings, _OPEN_POLICY)
    client = factory()
    assert isinstance(client, Client)
    assert isinstance(client.transport, StreamableHttpTransport)
    # The security property this whole factory exists for: plain Client +
    # an explicit transport object never sets forward_incoming_headers,
    # unlike fastmcp's ProxyClient convenience wrapper (which this code
    # deliberately avoids using). fastmcp v4 moved forward_incoming_headers
    # off the transport instance and onto the client's TransportOptions
    # bundle (client/transports/base.py); a plain Client never populates
    # it to True -- only ProxyClient does; BackendClient's options carry only
    # the relaying session class, so TransportOptions()'s own default (False)
    # applies.
    assert client._transport_options is not None
    assert client._transport_options.forward_incoming_headers is False


def test_client_factory_none_auth_type_applies_backend_timeout(settings: Any) -> None:
    spec = _spec(auth_type="none", timeout_seconds=5.0)
    client = _make_client_factory(spec, CredentialRegistry(), settings, _OPEN_POLICY)()
    assert client._session_kwargs["read_timeout_seconds"] == 5.0


@pytest.mark.parametrize("auth_type", ["x509", "krb5"])
async def test_client_factory_broker_token_auth_type_applies_backend_timeout(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch, auth_type: str
) -> None:
    # active_backend=None takes the tools/list-refresh path (connect without
    # raising the not-yet-supported error), so the timeout can be inspected
    # on the returned Client the same way as the "none" branch above.
    _patch_context(monkeypatch, make_principal(), active_backend=None)
    spec = _spec(auth_type=auth_type, timeout_seconds=5.0)
    client = await _make_client_factory(
        spec,
        CredentialRegistry(),
        settings,
        _OPEN_POLICY,
        broker_token_issuer=_make_issuer(),
    )()
    assert client._session_kwargs["read_timeout_seconds"] == 5.0


async def test_client_factory_bearer_auth_type_applies_backend_timeout(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_context(monkeypatch, make_principal(), active_backend=None)
    spec = _spec(auth_type="bearer", timeout_seconds=5.0)
    client = await _make_client_factory(
        spec, CredentialRegistry(), settings, _OPEN_POLICY
    )()
    assert client._session_kwargs["read_timeout_seconds"] == 5.0


def test_client_factory_installs_progress_and_log_forwarding_handlers(
    settings: Any,
) -> None:
    """PR A/B's client_factory deliberately builds a plain Client (never
    fastmcp's ProxyClient convenience wrapper) so the caller's inbound
    Authorization header is never forwarded -- see the security property
    documented on _make_client_factory. That convenience wrapper is also
    where fastmcp's progress/log *notification* forwarding defaults live, so
    a plain Client must opt into those explicitly (independently of header
    forwarding, which stays governed solely by the transport's default of
    False) or a backend's progress/log notifications would be swallowed
    (logged locally) instead of reaching the aggregator's own caller."""
    spec = _spec(auth_type="none")
    client = _make_client_factory(spec, CredentialRegistry(), settings, _OPEN_POLICY)()
    assert client._progress_handler is default_proxy_progress_handler
    # logging_callback is create_log_callback(handler)'s closure -- inspect
    # the closed-over handler directly rather than relying on identity of
    # the wrapper create_log_callback() returns.
    closure = inspect.getclosurevars(client._session_kwargs["logging_callback"])
    assert closure.nonlocals["handler"] is default_proxy_log_handler


def test_client_factory_none_auth_type_never_touches_credential_registry(
    settings: Any,
) -> None:
    spec = _spec(auth_type="none")
    # An empty registry would raise KeyError if resolve() were ever called
    # for this target -- proving auth_type="none" skips credential
    # resolution entirely rather than merely succeeding to find nothing.
    client = _make_client_factory(spec, CredentialRegistry(), settings, _OPEN_POLICY)()
    assert "Authorization" not in client.transport.headers


@pytest.mark.parametrize("auth_type", ["x509", "krb5"])
async def test_client_factory_broker_token_call_without_principal_raises(
    settings: Any, monkeypatch: pytest.MonkeyPatch, auth_type: str
) -> None:
    _patch_context(monkeypatch, None)
    spec = _spec(auth_type=auth_type)
    factory = _make_client_factory(
        spec,
        CredentialRegistry(),
        settings,
        _OPEN_POLICY,
        broker_token_issuer=_make_issuer(),
    )
    with pytest.raises(ToolError, match="principal"):
        await factory()


@pytest.mark.parametrize("auth_type", ["x509", "krb5"])
async def test_client_factory_broker_token_auth_type_lists_without_raising(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch, auth_type: str
) -> None:
    """A tools/list schema-cache refresh must still be able to connect to an
    x509 or krb5 backend to enumerate its tools -- only an actual tools/call
    (signalled by authorized_call_target matching this backend) hits the
    not-yet-supported error above."""
    _patch_context(monkeypatch, make_principal(), active_backend=None)
    spec = _spec(auth_type=auth_type)
    factory = _make_client_factory(
        spec,
        CredentialRegistry(),
        settings,
        _OPEN_POLICY,
        broker_token_issuer=_make_issuer(),
    )
    client = await factory()
    assert isinstance(client, Client)


async def test_client_factory_bearer_injects_minted_token_not_inbound(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    principal = make_principal(uid=1001)
    _patch_context(monkeypatch, principal)
    spec = _spec(auth_type="bearer")
    provider = _FakeProvider(token="minted-abc")
    registry = CredentialRegistry()
    registry.register(spec.name, provider)

    factory = _make_client_factory(spec, registry, settings, _OPEN_POLICY)
    client = await factory()

    assert client.transport.headers["Authorization"] == "Bearer minted-abc"
    assert (
        client.transport.headers["Authorization"]
        != f"Bearer {principal.raw_token.get_secret_value()}"
    )
    # See test_client_factory_builds_streamable_http_transport for why this is
    # _transport_options rather than a transport-level attribute in v4.
    assert client._transport_options is not None
    assert client._transport_options.forward_incoming_headers is False


def _status_transport(status_code: int) -> httpx2.MockTransport:
    return httpx2.MockTransport(lambda request: httpx2.Response(status_code))


async def _send_through(client: Client, status_code: int) -> None:
    """Send one request through *client*'s own httpx2 client factory, against a
    backend that answers *status_code* -- the path every MCP request takes."""
    http_client = client.transport.httpx_client_factory(
        transport=_status_transport(status_code)
    )
    async with http_client:
        await http_client.get("http://backend.invalid/mcp")


class TestUnauthorizedHook:
    """The httpx2 response hook that reports a backend's 401 for an injected
    credential (issue #344), ahead of _raise_for_401."""

    async def test_401_reports_and_still_raises(self) -> None:
        reported: list[None] = []

        async def _on_unauthorized() -> None:
            reported.append(None)

        http_client = unauthorized_raising_httpx_client_factory(
            on_unauthorized=_on_unauthorized, transport=_status_transport(401)
        )
        async with http_client:
            with pytest.raises(httpx2.HTTPStatusError):
                await http_client.get("http://backend.invalid/mcp")

        assert reported == [None]

    async def test_success_does_not_report(self) -> None:
        reported: list[None] = []

        async def _on_unauthorized() -> None:
            reported.append(None)

        http_client = unauthorized_raising_httpx_client_factory(
            on_unauthorized=_on_unauthorized, transport=_status_transport(200)
        )
        async with http_client:
            resp = await http_client.get("http://backend.invalid/mcp")

        assert resp.status_code == 200
        assert reported == []

    async def test_failing_report_is_logged_and_never_masks_the_401(self) -> None:
        async def _on_unauthorized() -> None:
            raise RuntimeError("token store unreachable")

        http_client = unauthorized_raising_httpx_client_factory(
            on_unauthorized=_on_unauthorized, transport=_status_transport(401)
        )
        with structlog.testing.capture_logs() as logs:
            async with http_client:
                with pytest.raises(httpx2.HTTPStatusError):
                    await http_client.get("http://backend.invalid/mcp")

        assert [e["event"] for e in logs] == ["aggregator.mark_rejected_failed"]
        assert logs[0]["log_level"] == "warning"


async def test_client_factory_bearer_call_reports_401_for_the_injected_token(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_context(monkeypatch, make_principal(subject="sub-abc"))
    spec = _spec(auth_type="bearer")
    provider = _FakeProvider(token="minted-abc")
    registry = CredentialRegistry()
    registry.register(spec.name, provider)

    client = await _make_client_factory(spec, registry, settings, _OPEN_POLICY)()
    with pytest.raises(httpx2.HTTPStatusError):
        await _send_through(client, 401)

    assert provider.rejected == [("sub-abc", "minted-abc")]


async def test_client_factory_bearer_list_time_reports_401_for_the_injected_token(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_context(monkeypatch, make_principal(subject="sub-abc"), active_backend=None)
    spec = _spec(auth_type="bearer")
    provider = _FakeProvider(token="minted-abc")
    registry = CredentialRegistry()
    registry.register(spec.name, provider)

    client = await _make_client_factory(spec, registry, settings, _OPEN_POLICY)()
    with pytest.raises(httpx2.HTTPStatusError):
        await _send_through(client, 401)

    assert provider.rejected == [("sub-abc", "minted-abc")]


async def test_client_factory_uncredentialed_list_time_401_reports_nothing(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 401 for a connection that carried no credential (the caller's mint
    failed) says nothing about any stored credential."""
    _patch_context(monkeypatch, make_principal(subject="sub-abc"), active_backend=None)
    spec = _spec(auth_type="bearer")
    provider = _FakeProvider(http_error=CredentialServiceError("token endpoint down"))
    registry = CredentialRegistry()
    registry.register(spec.name, provider)

    client = await _make_client_factory(spec, registry, settings, _OPEN_POLICY)()
    with pytest.raises(httpx2.HTTPStatusError):
        await _send_through(client, 401)

    assert provider.rejected == []


async def test_resolve_list_time_credential_bearer_reports_401_for_the_injected_token(
    make_principal,
) -> None:
    """The /v1 catalog listing path gets the same rejection report as /mcp."""
    spec = _spec(auth_type="bearer")
    provider = _FakeProvider(token="minted-abc")
    registry = CredentialRegistry()
    registry.register(spec.name, provider)

    resolved = await resolve_list_time_credential(
        spec, registry, make_principal(subject="sub-abc")
    )

    assert resolved.headers == {"Authorization": "Bearer minted-abc"}
    assert resolved.on_unauthorized is not None
    await resolved.on_unauthorized()
    assert provider.rejected == [("sub-abc", "minted-abc")]


async def test_client_factory_bearer_per_user_isolation(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two different principals calling the same backend must each get
    their own minted token -- proven with a fake provider that returns a
    distinguishable token per uid."""
    spec = _spec(auth_type="bearer")

    class _PerUserProvider(_FakeProvider):
        async def issue(
            self, principal, target, min_remaining_seconds=300, passphrase=None
        ):
            self.issue_calls.append((principal.uid, target))
            return IssuedCredential(
                cred_class=self.cred_class,
                target=target,
                kind=CredentialKind.BEARER,
                expires_at=time.time() + 3600,
                payload={"access_token": f"token-for-{principal.uid}"},
                audit_id="test-audit",
                source="test",
                execution_model=self.execution_model,
            )

    provider = _PerUserProvider()
    registry = CredentialRegistry()
    registry.register(spec.name, provider)
    factory = _make_client_factory(spec, registry, settings, _OPEN_POLICY)

    alice = make_principal(uid=111, unixname="alice")
    _patch_context(monkeypatch, alice)
    alice_client = await factory()

    bob = make_principal(uid=222, unixname="bob")
    _patch_context(monkeypatch, bob)
    bob_client = await factory()

    assert alice_client.transport.headers["Authorization"] == "Bearer token-for-111"
    assert bob_client.transport.headers["Authorization"] == "Bearer token-for-222"


async def test_client_factory_bearer_unknown_target_raises_tool_error(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _spec(auth_type="bearer", name="no-such-target")
    _patch_context(monkeypatch, make_principal(), active_backend=spec.name)
    factory = _make_client_factory(spec, CredentialRegistry(), settings, _OPEN_POLICY)

    with pytest.raises(ToolError):
        await factory()


async def test_client_factory_bearer_not_linked_raises_friendly_error(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_context(monkeypatch, make_principal())
    spec = _spec(auth_type="bearer")
    provider = _FakeProvider(linked=False)
    registry = CredentialRegistry()
    registry.register(spec.name, provider)

    with pytest.raises(ToolError, match="not linked") as excinfo:
        await _make_client_factory(spec, registry, settings, _OPEN_POLICY)()

    # Close the loop (issue #153): a model hitting this error is told which
    # diagnostic tools to call next rather than having to guess they exist.
    assert LIST_IDENTITIES_TOOL_NAME in str(excinfo.value)
    assert LIST_MCP_SERVERS_TOOL_NAME in str(excinfo.value)


async def test_client_factory_bearer_needs_unlock_raises_friendly_error(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_context(monkeypatch, make_principal())
    spec = _spec(auth_type="bearer")
    provider = _FakeProvider(
        needs_unlock=NeedsUnlockError(
            spec.name, "no cached proxy", unlock_endpoint="/v1/x509/proxy"
        )
    )
    registry = CredentialRegistry()
    registry.register(spec.name, provider)

    with pytest.raises(ToolError, match="portal") as excinfo:
        await _make_client_factory(spec, registry, settings, _OPEN_POLICY)()
    # unlock_endpoint is a POST-only /v1 path a browser cannot open (#551);
    # the person reading the error is sent to the Identities page instead.
    portal = settings.portal_url.rstrip("/")
    assert str(excinfo.value) == (
        f"Credential unlock required. Visit the portal: {portal}/identities"
    )


async def test_client_factory_bearer_needs_unlock_names_portal_deep_link(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an alias known, the unlock error deep-links to that provider's
    Identities card, the same URL the not-linked error and af_link_identity
    give, and never to the /v1 unlock_endpoint (#551)."""
    _patch_context(monkeypatch, make_principal())
    spec = _spec(auth_type="bearer")
    provider = _FakeProvider(
        needs_unlock=NeedsUnlockError(
            spec.name, "no cached proxy", unlock_endpoint="/v1/x509/proxy"
        )
    )
    registry = CredentialRegistry()
    registry.register(spec.name, provider)

    with pytest.raises(ToolError) as excinfo:
        await _make_client_factory(
            spec,
            registry,
            settings,
            _OPEN_POLICY,
            target_to_alias={spec.name: "x509"},
        )()

    portal = settings.portal_url.rstrip("/")
    assert str(excinfo.value) == (
        "Credential unlock required. Visit the portal: "
        f"{portal}/identities#identity-card-x509"
    )


async def test_client_factory_bearer_provider_credential_error_surfaces_detail(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_context(monkeypatch, make_principal())
    spec = _spec(auth_type="bearer")
    provider = _FakeProvider(
        http_error=CredentialNotFoundError("No ATLAS IAM token stored")
    )
    registry = CredentialRegistry()
    registry.register(spec.name, provider)

    with pytest.raises(ToolError, match="No ATLAS IAM token stored"):
        await _make_client_factory(spec, registry, settings, _OPEN_POLICY)()


async def test_client_factory_bearer_missing_principal_raises(
    settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_context(monkeypatch, None)
    spec = _spec(auth_type="bearer")
    factory = _make_client_factory(spec, CredentialRegistry(), settings, _OPEN_POLICY)

    with pytest.raises(ToolError):
        await factory()


async def test_client_factory_bearer_list_time_falls_back_when_no_provider_registered(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tools/list schema-cache refresh reuses the same client_factory as a
    real call, and attempts a best-effort mint too (issue #121) -- but an
    empty registry (no provider configured for this target at all) must
    still fall back to an uncredentialed connection rather than raising,
    exactly like a "none" backend would."""
    ctx = _patch_context(monkeypatch, make_principal(), active_backend=None)
    spec = _spec(auth_type="bearer")
    factory = _make_client_factory(spec, CredentialRegistry(), settings, _OPEN_POLICY)

    client = await factory()

    assert "Authorization" not in client.transport.headers
    assert ctx.recorded_state[f"__list_credential_status__:{spec.name}"] == (
        False,
        "unavailable",
    )


async def test_client_factory_bearer_list_time_skips_listing_when_not_linked(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller who has not linked the credential gets no listing at all, as
    for x509/krb5/servicex: the factory raises NotLinkedForListingError before
    minting anything or building a client, so the backend is never contacted."""
    _patch_context(monkeypatch, make_principal(), active_backend=None)
    spec = _spec(auth_type="bearer")
    provider = _FakeProvider(linked=False)
    registry = CredentialRegistry()
    registry.register(spec.name, provider)
    factory = _make_client_factory(spec, registry, settings, _OPEN_POLICY)

    with pytest.raises(NotLinkedForListingError) as excinfo:
        await factory()

    assert provider.issue_calls == []
    assert excinfo.value.rejected is False


async def test_client_factory_bearer_list_time_flags_a_rejected_credential(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rejected credential is not linked either, so no backend request; the
    exception says it was rejected so the listing outcome can say so."""
    _patch_context(monkeypatch, make_principal(), active_backend=None)
    spec = _spec(auth_type="bearer")
    provider = _FakeProvider(linked=False, rejected=True)
    registry = CredentialRegistry()
    registry.register(spec.name, provider)
    factory = _make_client_factory(spec, registry, settings, _OPEN_POLICY)

    with pytest.raises(NotLinkedForListingError) as excinfo:
        await factory()

    assert provider.issue_calls == []
    assert excinfo.value.rejected is True
    assert excinfo.value.expired is False


async def test_client_factory_bearer_list_time_flags_an_expired_credential(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An expired credential is not linked either, so no backend request; the
    exception says it expired so the listing outcome can say so."""
    _patch_context(monkeypatch, make_principal(), active_backend=None)
    spec = _spec(auth_type="bearer")
    provider = _FakeProvider(linked=False, expired=True)
    registry = CredentialRegistry()
    registry.register(spec.name, provider)
    factory = _make_client_factory(spec, registry, settings, _OPEN_POLICY)

    with pytest.raises(NotLinkedForListingError) as excinfo:
        await factory()

    assert provider.issue_calls == []
    assert excinfo.value.expired is True
    assert excinfo.value.rejected is False


async def test_client_factory_bearer_list_time_mint_failure_stays_unavailable(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A linked caller whose mint fails for an operational reason is not
    "not linked": the listing still connects without a credential and the
    outcome is classified "unavailable"."""
    ctx = _patch_context(monkeypatch, make_principal(), active_backend=None)
    spec = _spec(auth_type="bearer")
    provider = _FakeProvider(http_error=CredentialServiceError("token endpoint down"))
    registry = CredentialRegistry()
    registry.register(spec.name, provider)
    factory = _make_client_factory(spec, registry, settings, _OPEN_POLICY)

    client = await factory()

    assert "Authorization" not in client.transport.headers
    assert ctx.recorded_state[f"__list_credential_status__:{spec.name}"] == (
        False,
        "unavailable",
    )


async def test_client_factory_bearer_list_time_mints_when_entitled_and_linked(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The actual fix for issue #121: a tools/list-time connection for a
    linked, entitled caller carries a minted credential, not just an
    authorized tools/call."""
    policy = EntitlementPolicy(group_permissions={"atlas": ["read_data"]})
    principal = make_principal(groups=["atlas"])
    ctx = _patch_context(monkeypatch, principal, active_backend=None)
    spec = _spec(auth_type="bearer", required_permission="read_data")
    provider = _FakeProvider(token="minted-for-list")
    registry = CredentialRegistry()
    registry.register(spec.name, provider)
    factory = _make_client_factory(spec, registry, settings, policy)

    client = await factory()

    assert client.transport.headers["Authorization"] == "Bearer minted-for-list"
    assert ctx.recorded_state[f"__list_credential_status__:{spec.name}"] == (True, None)


async def test_client_factory_bearer_list_time_skips_mint_when_not_entitled(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller who lacks the backend's required_permission is skipped during
    a listing before any mint attempt or backend request --
    EntitlementMiddleware already hides this backend's tools from such a
    caller's own tools/list response, so both would be wasted work (proven
    with an empty issue_calls list on a provider that WOULD otherwise happily
    mint)."""
    policy = EntitlementPolicy(group_permissions={"atlas": ["read_data"]})
    principal = make_principal(groups=[])  # lacks read_data
    _patch_context(monkeypatch, principal, active_backend=None)
    spec = _spec(auth_type="bearer", required_permission="read_data")
    provider = _FakeProvider()
    registry = CredentialRegistry()
    registry.register(spec.name, provider)
    factory = _make_client_factory(spec, registry, settings, policy)

    with pytest.raises(NotEntitledForListingError):
        await factory()

    assert provider.issue_calls == []


async def test_observable_proxy_provider_records_list_failure_on_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_ObservableProxyProvider also records the classified tools/list
    failure reason onto the ServiceRegistry (ServiceRegistry.
    record_list_failure), alongside the structured
    'aggregator.service_list_failed' log -- so /v1/catalog's per-backend
    status derivation (issue #123) can factor in a recent listing failure
    without an extra live probe of its own."""
    ctx = _patch_context(monkeypatch, None, active_backend=None)
    ctx.recorded_state["__list_credential_status__:example"] = (False, "unavailable")

    async def _raising_factory() -> Client:
        raise ConnectionError("connection refused")

    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example", _raising_factory, registry=registry, policy=EntitlementPolicy()
    )

    with pytest.raises(ConnectionError):
        await provider._list_tools()

    assert await registry.recent_list_failure("example", "alice") == "unavailable"


async def test_observable_proxy_provider_clears_list_failure_on_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backend whose tools/list failed earlier and has since recovered
    must not stay reported "unavailable" forever -- otherwise a stale reason
    would keep /v1/catalog and af_list_mcp_servers surfacing a backend as
    unavailable for the rest of the broker pod's uptime even once its /mcp
    endpoint answers fine again. A successful _list_tools() must clear any
    reason recorded for this backend."""
    monkeypatch.setattr(
        aggregator.ProxyProvider, "_list_tools", AsyncMock(return_value=[])
    )

    registry = ServiceRegistry()
    registry.register(_spec())
    await registry.record_list_failure("example", "unavailable", "alice")

    async def _factory() -> Client:
        raise AssertionError(
            "ProxyProvider._list_tools is stubbed; should never call the client factory"
        )

    provider = aggregator._ObservableProxyProvider(
        "example", _factory, registry=registry, policy=EntitlementPolicy()
    )

    await provider._list_tools()

    assert await registry.recent_list_failure("example", "alice") is None


async def test_observable_proxy_provider_records_unauthorized_per_subject(
    monkeypatch: pytest.MonkeyPatch, make_principal
) -> None:
    """A caller-specific failure ("unauthorized") is recorded against the
    subject whose listing failed -- not against the whole service, where
    every other caller's catalog status would pick it up."""
    ctx = _patch_context(
        monkeypatch, make_principal(subject="alice"), active_backend=None
    )
    ctx.recorded_state["__list_credential_status__:example"] = (True, None)

    request = httpx2.Request("GET", "http://example.invalid")
    unauthorized = httpx2.HTTPStatusError(
        "unauthorized", request=request, response=httpx2.Response(401, request=request)
    )

    async def _factory() -> Client:
        raise unauthorized

    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example", _factory, registry=registry, policy=EntitlementPolicy()
    )

    with pytest.raises(Exception):  # noqa: B017, PT011 -- fastmcp rewraps the 401
        await provider._list_tools()

    assert await registry.recent_list_failure("example", "alice") == "unauthorized"
    assert await registry.recent_list_failure("example", "bob") is None


async def test_observable_proxy_provider_success_clears_only_own_subject_record(
    monkeypatch: pytest.MonkeyPatch, make_principal
) -> None:
    """A successful listing by one subject clears that subject's own
    caller-specific record, leaving another subject's rejected credential
    on record."""
    monkeypatch.setattr(
        aggregator.ProxyProvider, "_list_tools", AsyncMock(return_value=[])
    )
    _patch_context(monkeypatch, make_principal(subject="alice"), active_backend=None)

    registry = ServiceRegistry()
    registry.register(_spec())
    await registry.record_list_failure("example", "unauthorized", "alice")
    await registry.record_list_failure("example", "unauthorized", "bob")

    async def _factory() -> Client:
        raise AssertionError("ProxyProvider._list_tools is stubbed")

    provider = aggregator._ObservableProxyProvider(
        "example", _factory, registry=registry, policy=EntitlementPolicy()
    )

    await provider._list_tools()

    assert await registry.recent_list_failure("example", "alice") is None
    assert await registry.recent_list_failure("example", "bob") == "unauthorized"


@pytest.mark.parametrize(
    ("failure", "expected_reason", "expected_level"),
    [
        (NotLinkedForListingError("not linked"), "not_linked", "info"),
        (
            NotLinkedForListingError("PAT", session_required=True),
            "session_required",
            "info",
        ),
        (
            NotLinkedForListingError("rejected", rejected=True),
            "unauthorized",
            "warning",
        ),
        (NotLinkedForListingError("expired", expired=True), "expired", "info"),
        (
            httpx2.HTTPStatusError(
                "unauthorized",
                request=httpx2.Request("GET", "http://example.invalid"),
                response=httpx2.Response(
                    401, request=httpx2.Request("GET", "http://example.invalid")
                ),
            ),
            "unauthorized",
            "warning",
        ),
    ],
    ids=[
        "not_linked",
        "session_required",
        "rejected_stored_credential",
        "expired_stored_credential",
        "rejected_by_backend",
    ],
)
async def test_observable_proxy_provider_logs_unlinked_listing_failure_at_info(
    monkeypatch: pytest.MonkeyPatch,
    make_principal,
    failure: Exception,
    expected_reason: str,
    expected_level: str,
) -> None:
    """A caller with no credential is "not_linked" -- an expected state,
    logged at INFO and recorded against that caller -- while a backend 401 to
    an injected credential is "unauthorized" (WARNING)."""
    ctx = _patch_context(
        monkeypatch, make_principal(subject="alice"), active_backend=None
    )
    ctx.recorded_state["__list_credential_status__:example"] = (True, None)

    async def _factory() -> Client:
        raise failure

    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example", _factory, registry=registry, policy=EntitlementPolicy()
    )

    with (
        structlog.testing.capture_logs() as logs,
        pytest.raises(Exception),  # noqa: B017, PT011 -- fastmcp rewraps the 401
    ):
        await provider._list_tools()

    [entry] = [e for e in logs if e["event"] == "aggregator.service_list_failed"]
    assert entry["reason"] == expected_reason
    assert entry["log_level"] == expected_level
    assert await registry.recent_list_failure("example", "alice") == expected_reason


async def test_observable_proxy_provider_get_tool_short_circuits_on_prefix_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``route_prefix``-carrying provider (apply_namespace: false) is asked
    about every tool name in an aggregate tools/call, since fastmcp only
    pre-filters by prefix for namespaced mounts. A name that doesn't start
    with this backend's own prefix can never be one of its tools, so
    ``_get_tool`` must return None immediately -- without a cold-cache
    ``_list_tools()`` round trip (and the credential mint inside
    client_factory that a real one would trigger)."""
    list_tools = AsyncMock(return_value=[])
    monkeypatch.setattr(aggregator._ObservableProxyProvider, "_list_tools", list_tools)

    async def _factory() -> Client:
        raise AssertionError("client_factory must not be called for a prefix mismatch")

    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        _factory,
        registry=registry,
        policy=EntitlementPolicy(),
        route_prefix="ami",
    )

    tool = await provider._get_tool("servicex_get_dataset")

    assert tool is None
    list_tools.assert_not_awaited()


async def test_observable_proxy_provider_get_tool_delegates_on_prefix_match() -> None:
    """A name that DOES start with the un-namespaced provider's own prefix
    must still resolve normally -- the short-circuit only rules out names
    that can't belong to this backend. Exercised through a fake client
    (rather than mocking ``_list_tools``) so the real cache-population path
    in fastmcp's base ``_get_tool``/``_list_tools`` runs unmodified."""
    mcp_tool = McpTool(name="ami_get_dataset_info", input_schema={"type": "object"})

    class _FakeClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def list_tools(self) -> list[McpTool]:
            return [mcp_tool]

    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        _FakeClient,
        registry=registry,
        policy=EntitlementPolicy(),
        route_prefix="ami",
    )

    tool = await provider._get_tool("ami_get_dataset_info")

    assert tool is not None
    assert tool.name == "ami_get_dataset_info"


async def test_observable_proxy_provider_get_tool_namespaced_unaffected() -> None:
    """A namespaced provider (``route_prefix=None``, the default -- fastmcp
    itself already restricts which names it's ever asked about) must keep
    delegating to the base ``_get_tool`` for any name, exactly as before this
    change."""
    mcp_tool = McpTool(name="anything_at_all", input_schema={"type": "object"})

    class _FakeClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def list_tools(self) -> list[McpTool]:
            return [mcp_tool]

    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example", _FakeClient, registry=registry, policy=EntitlementPolicy()
    )

    tool = await provider._get_tool("anything_at_all")

    assert tool is not None
    assert tool.name == "anything_at_all"


def _proxy_tools(*names: str) -> list[ProxyTool]:
    return [
        ProxyTool.from_mcp_tool(
            lambda: None, McpTool(name=name, input_schema={"type": "object"})
        )
        for name in names
    ]


@pytest.mark.parametrize(
    ("advertised", "expected_unroutable"),
    [
        # One stray tool among routable ones.
        (
            ("ami_get_dataset_info", "servicex_list_datasets"),
            ("servicex_list_datasets",),
        ),
        # A backend rename: every tool lost the configured prefix, more of
        # them than the warning's sample holds.
        (
            (
                "aos_inspect",
                "aos_query",
                "aos_search",
                "aos_aggregate",
                "aos_describe",
                "aos_extra",
            ),
            (
                "aos_aggregate",
                "aos_describe",
                "aos_extra",
                "aos_inspect",
                "aos_query",
                "aos_search",
            ),
        ),
    ],
)
async def test_observable_proxy_provider_summarizes_tool_prefix_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    advertised: tuple[str, ...],
    expected_unroutable: tuple[str, ...],
) -> None:
    """route_prefix set means a tool this backend advertises without that
    prefix can never be reached through _get_tool's short-circuit above (and
    EntitlementMiddleware denies it for matching no service prefix) -- warn
    so the mismatch is visible in logs instead of leaving the tool silently
    dead on arrival. One summary event per refresh, not one per tool, and the
    routing outcome is recorded on the registry for drift/status/metrics."""
    tools_in = _proxy_tools(*advertised)
    monkeypatch.setattr(
        aggregator.ProxyProvider, "_list_tools", AsyncMock(return_value=tools_in)
    )

    registry = ServiceRegistry()
    registry.register(_spec())

    async def _factory() -> Client:
        raise AssertionError("ProxyProvider._list_tools is stubbed above")

    provider = aggregator._ObservableProxyProvider(
        "example",
        _factory,
        registry=registry,
        policy=EntitlementPolicy(),
        route_prefix="ami",
    )

    with structlog.testing.capture_logs() as logs:
        tools = await provider._list_tools()

    assert tools == tools_in
    mismatch_events = [
        entry for entry in logs if entry["event"] == "aggregator.tool_prefix_mismatch"
    ]
    assert len(mismatch_events) == 1
    assert mismatch_events[0]["service"] == "example"
    assert mismatch_events[0]["prefix"] == "ami"
    assert mismatch_events[0]["count"] == len(expected_unroutable)
    assert mismatch_events[0]["sample"] == list(expected_unroutable[:5])

    routing = registry.tool_routing("example")
    assert routing == ToolRouting(
        service="example", advertised=len(advertised), unroutable=expected_unroutable
    )
    assert routing.routable == len(advertised) - len(expected_unroutable)
    assert metrics.service_tools_advertised.labels(
        service="example"
    )._value.get() == len(advertised)
    assert (
        metrics.service_tools_routable.labels(service="example")._value.get()
        == routing.routable
    )


async def test_observable_proxy_provider_records_routing_without_warning_when_healthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every tool matches the route prefix (or the service is namespaced):
    no mismatch warning, and the recorded routing has nothing unroutable."""
    tools_in = _proxy_tools("ami_get_dataset_info", "ami_list_datasets")
    monkeypatch.setattr(
        aggregator.ProxyProvider, "_list_tools", AsyncMock(return_value=tools_in)
    )

    registry = ServiceRegistry()
    registry.register(_spec())

    async def _factory() -> Client:
        raise AssertionError("ProxyProvider._list_tools is stubbed above")

    provider = aggregator._ObservableProxyProvider(
        "example",
        _factory,
        registry=registry,
        policy=EntitlementPolicy(),
        route_prefix="ami",
    )

    with structlog.testing.capture_logs() as logs:
        await provider._list_tools()

    assert not [e for e in logs if e["event"] == "aggregator.tool_prefix_mismatch"]
    assert registry.tool_routing("example") == ToolRouting(
        service="example", advertised=2, unroutable=()
    )


# ---------------------------------------------------------------------------
# exclude_tools (issue #173): a service's ProxyProvider must omit configured
# native tool names from tools/list AND refuse them on tools/call exactly
# like a name the backend never advertised -- e.g. condor-mcp's
# infrastructure-facing advertise_to_collector.
# ---------------------------------------------------------------------------


async def test_observable_proxy_provider_get_tool_returns_none_for_excluded_tool_before_delegating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tools/call resolving an excluded name must fail exactly like one for
    a name the backend never advertised at all. fastmcp's base _get_tool()
    reads self._tools_cache directly -- populated unfiltered by the base
    _list_tools() -- so filtering only the tools/list response is not
    enough; a direct _get_tool() lookup would still resolve it. The
    exclusion must short-circuit _get_tool() itself, before any cold-cache
    tools/list round trip (and the credential mint inside client_factory a
    real one would trigger)."""
    list_tools = AsyncMock(return_value=[])
    monkeypatch.setattr(aggregator._ObservableProxyProvider, "_list_tools", list_tools)

    async def _factory() -> Client:
        raise AssertionError("client_factory must not be called for an excluded tool")

    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        _factory,
        registry=registry,
        policy=EntitlementPolicy(),
        exclude_tools=frozenset({"advertise_to_collector"}),
    )

    tool = await provider._get_tool("advertise_to_collector")

    assert tool is None
    list_tools.assert_not_awaited()


async def test_observable_proxy_provider_get_tool_still_resolves_non_excluded_tool() -> (
    None
):
    """exclude_tools only rules out its own names -- exercised through a fake
    client (not a mocked _list_tools) so the real cache-population path in
    fastmcp's base _get_tool()/_list_tools() runs unmodified."""
    mcp_tool = McpTool(name="query_jobs", input_schema={"type": "object"})

    class _FakeClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def list_tools(self) -> list[McpTool]:
            return [mcp_tool]

    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        _FakeClient,
        registry=registry,
        policy=EntitlementPolicy(),
        exclude_tools=frozenset({"advertise_to_collector"}),
    )

    tool = await provider._get_tool("query_jobs")

    assert tool is not None
    assert tool.name == "query_jobs"


async def test_observable_proxy_provider_list_tools_omits_excluded_tool_namespaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tools/list must omit an excluded native name for a namespaced service
    (apply_namespace defaults true, route_prefix=None) -- the provider always
    sees native (pre-namespace) names regardless of namespacing, since
    fastmcp's Namespace transform adds the "<prefix>_" prefix from outside,
    after the provider (see registry.py's namespaced_tool_name docstring)."""
    kept = ProxyTool.from_mcp_tool(
        lambda: None, McpTool(name="query_jobs", input_schema={"type": "object"})
    )
    excluded = ProxyTool.from_mcp_tool(
        lambda: None,
        McpTool(name="advertise_to_collector", input_schema={"type": "object"}),
    )
    monkeypatch.setattr(
        aggregator.ProxyProvider,
        "_list_tools",
        AsyncMock(return_value=[kept, excluded]),
    )

    registry = ServiceRegistry()
    registry.register(_spec())

    async def _factory() -> Client:
        raise AssertionError("ProxyProvider._list_tools is stubbed above")

    provider = aggregator._ObservableProxyProvider(
        "example",
        _factory,
        registry=registry,
        policy=EntitlementPolicy(),
        exclude_tools=frozenset({"advertise_to_collector"}),
    )

    tools = await provider._list_tools()

    assert [t.name for t in tools] == ["query_jobs"]


async def test_observable_proxy_provider_list_tools_omits_excluded_tool_unnamespaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same omission for an apply_namespace: false service, where native
    names already carry the backend's own self-declared prefix -- an
    exclude_tools entry must match the exact name the provider sees, prefix
    included."""
    kept = ProxyTool.from_mcp_tool(
        lambda: None,
        McpTool(name="condor_query_jobs", input_schema={"type": "object"}),
    )
    excluded = ProxyTool.from_mcp_tool(
        lambda: None,
        McpTool(name="condor_advertise_to_collector", input_schema={"type": "object"}),
    )
    monkeypatch.setattr(
        aggregator.ProxyProvider,
        "_list_tools",
        AsyncMock(return_value=[kept, excluded]),
    )

    registry = ServiceRegistry()
    registry.register(_spec())

    async def _factory() -> Client:
        raise AssertionError("ProxyProvider._list_tools is stubbed above")

    provider = aggregator._ObservableProxyProvider(
        "example",
        _factory,
        registry=registry,
        policy=EntitlementPolicy(),
        route_prefix="condor",
        exclude_tools=frozenset({"condor_advertise_to_collector"}),
    )

    tools = await provider._list_tools()

    assert [t.name for t in tools] == ["condor_query_jobs"]


async def test_observable_proxy_provider_warns_once_on_exclude_tools_typo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured exclude_tools name that never appears in the backend's
    listing is likely a typo -- warn so it's visible in logs, but only once
    per service per process, not on every uncached tools/list."""
    tool = ProxyTool.from_mcp_tool(
        lambda: None, McpTool(name="query_jobs", input_schema={"type": "object"})
    )
    monkeypatch.setattr(
        aggregator.ProxyProvider, "_list_tools", AsyncMock(return_value=[tool])
    )

    registry = ServiceRegistry()
    registry.register(_spec())

    async def _factory() -> Client:
        raise AssertionError("ProxyProvider._list_tools is stubbed above")

    provider = aggregator._ObservableProxyProvider(
        "example",
        _factory,
        registry=registry,
        policy=EntitlementPolicy(),
        exclude_tools=frozenset({"advertsie_to_collector"}),  # deliberate typo
    )

    with structlog.testing.capture_logs() as logs:
        await provider._list_tools()
        await provider._list_tools()

    typo_events = [
        entry
        for entry in logs
        if entry["event"] == "aggregator.exclude_tools_not_found"
    ]
    assert len(typo_events) == 1
    assert typo_events[0]["service"] == "example"
    assert typo_events[0]["tools"] == ["advertsie_to_collector"]


async def test_observable_proxy_provider_no_typo_warning_when_exclude_tools_all_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = ProxyTool.from_mcp_tool(
        lambda: None,
        McpTool(name="advertise_to_collector", input_schema={"type": "object"}),
    )
    monkeypatch.setattr(
        aggregator.ProxyProvider, "_list_tools", AsyncMock(return_value=[tool])
    )

    registry = ServiceRegistry()
    registry.register(_spec())

    async def _factory() -> Client:
        raise AssertionError("ProxyProvider._list_tools is stubbed above")

    provider = aggregator._ObservableProxyProvider(
        "example",
        _factory,
        registry=registry,
        policy=EntitlementPolicy(),
        exclude_tools=frozenset({"advertise_to_collector"}),
    )

    with structlog.testing.capture_logs() as logs:
        await provider._list_tools()

    assert not [
        entry
        for entry in logs
        if entry["event"] == "aggregator.exclude_tools_not_found"
    ]


# ---------------------------------------------------------------------------
# Per-(subject, service) tools/list cache (issue #320)
# ---------------------------------------------------------------------------


class _FakeClock:
    """Stand-in for the ``time`` module's ``monotonic()``, patched in as
    ``aggregator.time`` -- mirrors ``_patch_context``'s "patch the name
    aggregator imports it under" pattern, so only aggregator.py's own
    ``time.monotonic()`` calls are affected, not asyncio's internals or any
    other module's. Lets TTL/negative-cache tests advance the clock
    deterministically instead of sleeping real seconds."""

    def __init__(self) -> None:
        self._now = 0.0

    def monotonic(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


def _resource(name: str) -> McpResource:
    return McpResource(uri=f"mem://{name}", name=name)


def _resource_template(name: str) -> McpResourceTemplate:
    return McpResourceTemplate(uri_template=f"mem://{name}/{{id}}", name=name)


def _prompt(name: str) -> McpPrompt:
    return McpPrompt(name=name)


# Builds a raw item of the right shape for each ``_LIST_KIND_CASES``
# ``client_attr`` -- fastmcp's own ``ProxyResource``/``ProxyTemplate``/
# ``ProxyPrompt.from_mcp_*`` factories expect real mcp_types objects, not
# plain strings, so the generic every-kind tests below build one per kind.
_ITEM_BUILDERS: dict[str, Any] = {
    "tools": _tool,
    "resources": _resource,
    "resource_templates": _resource_template,
    "prompts": _prompt,
}


async def test_list_tools_cache_hit_within_ttl_skips_second_upstream_call(
    monkeypatch: pytest.MonkeyPatch, make_principal
) -> None:
    client = _CountingListClient(tools=[_tool("widget_a")])
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    _patch_context(monkeypatch, make_principal(subject="alice"), active_backend=None)

    first = await provider._list_tools()
    second = await provider._list_tools()

    assert [t.name for t in first] == ["widget_a"]
    assert [t.name for t in second] == ["widget_a"]
    assert client.call_count == 1


def _injected_401_error() -> httpx2.HTTPStatusError:
    request = httpx2.Request("GET", "http://example.invalid")
    return httpx2.HTTPStatusError(
        "unauthorized", request=request, response=httpx2.Response(401, request=request)
    )


async def test_list_tools_still_caches_a_401_with_no_credential_injected(
    monkeypatch: pytest.MonkeyPatch, make_principal
) -> None:
    """An unlinked caller's uncredentialed 401 (rucio-mcp) stays
    negative-cached: nothing changed that a retry could pick up."""
    client = _CountingListClient(error=_injected_401_error())
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    ctx = _patch_context(
        monkeypatch, make_principal(subject="alice"), active_backend=None
    )
    ctx.recorded_state["__list_credential_status__:example"] = (False, "not_linked")

    for _ in range(2):
        with pytest.raises(McpError):
            await provider._list_tools()

    assert client.call_count == 1


async def test_list_tools_per_subject_isolation_one_401_one_success(
    monkeypatch: pytest.MonkeyPatch, make_principal
) -> None:
    """Two principals against the same service: alice's upstream listing
    401s, bob's succeeds -- neither may be served the other's cached
    outcome. Alice is unlinked (no credential injected, the rucio-mcp case),
    so her 401 is negative-cached; an injected credential's 401 is not (see
    test_list_tools_does_not_cache_a_401_for_an_injected_credential)."""
    request = httpx2.Request("GET", "http://example.invalid")
    response = httpx2.Response(401, request=request)
    unauthorized = httpx2.HTTPStatusError(
        "unauthorized", request=request, response=response
    )
    alice_client = _CountingListClient(error=unauthorized)
    bob_client = _CountingListClient(tools=[_tool("widget_a")])

    registry = ServiceRegistry()
    registry.register(_spec())
    clients = {"alice": alice_client, "bob": bob_client}

    def _factory() -> Any:
        raise AssertionError("unused -- clients selected per call below")

    provider = aggregator._ObservableProxyProvider(
        "example",
        _factory,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )

    for subject, client in clients.items():
        ctx = _patch_context(
            monkeypatch, make_principal(subject=subject), active_backend=None
        )
        ctx.recorded_state["__list_credential_status__:example"] = (
            (False, "not_linked") if subject == "alice" else (True, None)
        )
        monkeypatch.setattr(provider, "client_factory", lambda c=client: c)
        if subject == "alice":
            with pytest.raises(McpError):
                await provider._list_tools()
        else:
            tools = await provider._list_tools()
            assert [t.name for t in tools] == ["widget_a"]

    # Re-querying each subject again must still reflect their own outcome --
    # bob's success must never leak into alice's still-cached failure, and
    # vice versa.
    _patch_context(monkeypatch, make_principal(subject="alice"), active_backend=None)
    with pytest.raises(McpError):
        await provider._list_tools()
    assert alice_client.call_count == 1  # still cached, no retry yet

    _patch_context(monkeypatch, make_principal(subject="bob"), active_backend=None)
    tools = await provider._list_tools()
    assert [t.name for t in tools] == ["widget_a"]
    assert bob_client.call_count == 1  # still cached


async def test_list_tools_per_service_independent(
    monkeypatch: pytest.MonkeyPatch, make_principal
) -> None:
    """Two providers (two services) for the same subject cache independently
    -- one backend's listing never counts against another's cache."""
    registry = ServiceRegistry()
    registry.register(_spec(name="svc-a", prefix="a"))
    registry.register(_spec(name="svc-b", prefix="b"))
    client_a = _CountingListClient(tools=[_tool("a_widget")])
    client_b = _CountingListClient(tools=[_tool("b_widget")])
    provider_a = aggregator._ObservableProxyProvider(
        "svc-a",
        lambda: client_a,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    provider_b = aggregator._ObservableProxyProvider(
        "svc-b",
        lambda: client_b,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    _patch_context(monkeypatch, make_principal(subject="alice"), active_backend=None)

    await provider_a._list_tools()
    await provider_b._list_tools()
    await provider_a._list_tools()
    await provider_b._list_tools()

    assert client_a.call_count == 1
    assert client_b.call_count == 1


async def test_list_tools_ttl_expiry_refetches(
    monkeypatch: pytest.MonkeyPatch, make_principal
) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(aggregator, "time", clock)
    client = _CountingListClient(tools=[_tool("widget_a")])
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=100.0,
    )
    _patch_context(monkeypatch, make_principal(subject="alice"), active_backend=None)

    await provider._list_tools()
    clock.advance(50.0)
    await provider._list_tools()
    assert client.call_count == 1  # still within TTL

    clock.advance(51.0)  # total 101s elapsed since the first fetch
    await provider._list_tools()
    assert client.call_count == 2


async def test_list_tools_cache_ttl_zero_disables_cache(
    monkeypatch: pytest.MonkeyPatch, make_principal
) -> None:
    client = _CountingListClient(tools=[_tool("widget_a")])
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=0.0,
    )
    _patch_context(monkeypatch, make_principal(subject="alice"), active_backend=None)

    await provider._list_tools()
    await provider._list_tools()

    assert client.call_count == 2


async def test_list_tools_negative_cache_reraises_without_relogging_then_retries_after_expiry(
    monkeypatch: pytest.MonkeyPatch, make_principal
) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(aggregator, "time", clock)
    error = ConnectionError("connection refused")
    client = _CountingListClient(error=error)
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    ctx = _patch_context(
        monkeypatch, make_principal(subject="alice"), active_backend=None
    )
    ctx.recorded_state["__list_credential_status__:example"] = (False, "unavailable")

    with structlog.testing.capture_logs() as logs:
        with pytest.raises(ConnectionError):
            await provider._list_tools()
        with pytest.raises(ConnectionError):
            await provider._list_tools()

    assert client.call_count == 1  # second call served from the negative cache
    failure_logs = [
        entry for entry in logs if entry["event"] == "aggregator.service_list_failed"
    ]
    assert len(failure_logs) == 1  # not re-logged on the cached re-raise
    assert await registry.recent_list_failure("example", "alice") == "unavailable"

    # Past the negative TTL (30s): retried, not served stale.
    clock.advance(31.0)
    with pytest.raises(ConnectionError):
        await provider._list_tools()
    assert client.call_count == 2


async def test_list_tools_single_flight_concurrent_calls_one_upstream_listing(
    monkeypatch: pytest.MonkeyPatch, make_principal
) -> None:
    release = asyncio.Event()
    client = _CountingListClient(tools=[_tool("widget_a")], wait_for=release)
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    _patch_context(monkeypatch, make_principal(subject="alice"), active_backend=None)

    tasks = [asyncio.create_task(provider._list_tools()) for _ in range(5)]
    await asyncio.sleep(0)  # let every task reach the (shared) upstream call
    assert client.call_count == 1  # single-flight: one in-flight listing
    release.set()
    results = await asyncio.gather(*tasks)

    assert client.call_count == 1
    for tools in results:
        assert [t.name for t in tools] == ["widget_a"]


async def test_list_tools_bypasses_cache_without_principal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _CountingListClient(tools=[_tool("widget_a")])
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    _patch_context(monkeypatch, None, active_backend=None)

    await provider._list_tools()
    await provider._list_tools()

    assert client.call_count == 2


async def test_invalidate_subject_drops_only_that_subject(
    monkeypatch: pytest.MonkeyPatch, make_principal
) -> None:
    client = _CountingListClient(tools=[_tool("widget_a")])
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    _patch_context(monkeypatch, make_principal(subject="alice"), active_backend=None)
    await provider._list_tools()
    _patch_context(monkeypatch, make_principal(subject="bob"), active_backend=None)
    await provider._list_tools()
    assert client.call_count == 2

    provider.invalidate_subject("alice")

    _patch_context(monkeypatch, make_principal(subject="bob"), active_backend=None)
    await provider._list_tools()
    assert client.call_count == 2  # bob still cached

    _patch_context(monkeypatch, make_principal(subject="alice"), active_backend=None)
    await provider._list_tools()
    assert client.call_count == 3  # alice's entry was dropped, refetched


async def test_invalidate_subject_cache_helper_targets_one_service(
    monkeypatch: pytest.MonkeyPatch, make_principal, settings: Any
) -> None:
    client_a = _CountingListClient(tools=[_tool("widget")])
    client_b = _CountingListClient(tools=[_tool("widget")])
    mcp, backend_providers = _build_namespaced_aggregator(
        monkeypatch, settings, {"svc-a": client_a, "svc-b": client_b}
    )
    _patch_context(monkeypatch, make_principal(subject="alice"), active_backend=None)
    await mcp._list_tools()
    assert (client_a.call_count, client_b.call_count) == (1, 1)

    aggregator.invalidate_subject_cache(backend_providers, "alice", target="svc-a")
    await mcp._list_tools()

    assert client_a.call_count == 2  # svc-a's cache was dropped
    assert client_b.call_count == 1  # svc-b untouched


async def test_invalidate_subject_cache_helper_targets_all_services_when_none(
    monkeypatch: pytest.MonkeyPatch, make_principal, settings: Any
) -> None:
    client_a = _CountingListClient(tools=[_tool("widget")])
    client_b = _CountingListClient(tools=[_tool("widget")])
    mcp, backend_providers = _build_namespaced_aggregator(
        monkeypatch, settings, {"svc-a": client_a, "svc-b": client_b}
    )
    _patch_context(monkeypatch, make_principal(subject="alice"), active_backend=None)
    await mcp._list_tools()

    aggregator.invalidate_subject_cache(backend_providers, "alice")
    await mcp._list_tools()

    assert client_a.call_count == 2
    assert client_b.call_count == 2


async def test_invalidate_all_subject_caches_drops_every_subject_on_every_service(
    monkeypatch: pytest.MonkeyPatch, make_principal, settings: Any
) -> None:
    client_a = _CountingListClient(tools=[_tool("widget")])
    client_b = _CountingListClient(tools=[_tool("widget")])
    mcp, backend_providers = _build_namespaced_aggregator(
        monkeypatch, settings, {"svc-a": client_a, "svc-b": client_b}
    )
    for subject in ("alice", "bob"):
        _patch_context(
            monkeypatch, make_principal(subject=subject), active_backend=None
        )
        await mcp._list_tools()
    assert (client_a.call_count, client_b.call_count) == (2, 2)

    aggregator.invalidate_all_subject_caches(backend_providers)

    for subject in ("alice", "bob"):
        _patch_context(
            monkeypatch, make_principal(subject=subject), active_backend=None
        )
        await mcp._list_tools()
    assert (client_a.call_count, client_b.call_count) == (4, 4)


async def test_invalidate_subject_reaches_backend_instead_of_cached_negative_entry(
    monkeypatch: pytest.MonkeyPatch, make_principal
) -> None:
    """A cached listing failure is dropped by invalidation, so the next
    tools/list reaches the backend without waiting out the negative TTL."""
    client = _CountingListClient(error=ConnectionError("refused"))
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    ctx = _patch_context(
        monkeypatch, make_principal(subject="alice"), active_backend=None
    )
    ctx.recorded_state["__list_credential_status__:example"] = (False, "unavailable")
    with pytest.raises(ConnectionError):
        await provider._list_tools()
    assert client.call_count == 1

    client.error = None
    client.tools = [_tool("widget_a")]
    provider.invalidate_subject("alice")

    tools = await provider._list_tools()
    assert client.call_count == 2
    assert [t.name for t in tools] == ["widget_a"]


async def test_invalidate_subject_keeps_the_service_wide_failure_record() -> None:
    """A link or revoke by one caller must not clear a still-true
    service-wide ``unavailable`` for anyone, including that caller."""
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        _CountingListClient,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    await registry.record_list_failure("example", "unavailable", None)
    await registry.record_list_failure("example", "not_linked", "alice")

    provider.invalidate_subject("alice")

    assert await registry.recent_list_failure("example", "alice") == "unavailable"
    assert await registry.recent_list_failure("example", "bob") == "unavailable"
    await registry.clear_list_failure("example", None)  # drop the service-wide reason
    assert await registry.recent_list_failure("example", "alice") is None


async def test_invalidate_subject_clears_only_that_subjects_list_failure_record() -> (
    None
):
    registry = ServiceRegistry()
    registry.register(_spec(name="svc-a", prefix="a"))
    registry.register(_spec(name="svc-b", prefix="b"))
    provider_a = aggregator._ObservableProxyProvider(
        "svc-a",
        _CountingListClient,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    await registry.record_list_failure("svc-a", "not_linked", "alice")
    await registry.record_list_failure("svc-a", "not_linked", "bob")
    await registry.record_list_failure("svc-b", "not_linked", "alice")

    provider_a.invalidate_subject("alice")

    assert await registry.recent_list_failure("svc-a", "alice") is None
    assert await registry.recent_list_failure("svc-a", "bob") == "not_linked"
    assert await registry.recent_list_failure("svc-b", "alice") == "not_linked"


# ---------------------------------------------------------------------------
# Per-(subject, service) listing cache generalized to every kind
# (tools/resources/resource templates/prompts) -- production symptom:
# resources/prompts fanned out to every backend uncached on every reconnect,
# exactly like tools/list before issue #320's cache. All four kinds share
# one mechanism (_ObservableProxyProvider._cached_list); these tests pin that
# resources/resource-templates/prompts get identical semantics to tools
# without re-testing every tools-specific edge case four times over -- the
# classify/log/record_list_failure behavior stays tools-only (see
# _list_tools_uncached), so it is not exercised here.
# ---------------------------------------------------------------------------

_LIST_KIND_CASES = [
    ("_list_tools", "tools"),
    ("_list_resources", "resources"),
    ("_list_resource_templates", "resource_templates"),
    ("_list_prompts", "prompts"),
]


@pytest.mark.parametrize(("method_name", "client_attr"), _LIST_KIND_CASES)
async def test_list_does_not_cache_a_401_for_an_injected_credential(
    monkeypatch: pytest.MonkeyPatch,
    make_principal,
    method_name: str,
    client_attr: str,
) -> None:
    """A 401 for an injected credential has just refreshed or rejected it
    (issue #344), so the next listing must try again rather than replay the
    cached failure for 30 seconds."""
    client = _CountingListClient(error=_injected_401_error())
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    ctx = _patch_context(
        monkeypatch, make_principal(subject="alice"), active_backend=None
    )
    ctx.recorded_state["__list_credential_status__:example"] = (True, None)

    for _ in range(2):
        with pytest.raises(McpError):
            await getattr(provider, method_name)()

    assert client.call_count == 2


@pytest.mark.parametrize(("method_name", "client_attr"), _LIST_KIND_CASES)
async def test_list_cache_hit_within_ttl_skips_second_upstream_call_every_kind(
    monkeypatch: pytest.MonkeyPatch,
    make_principal,
    method_name: str,
    client_attr: str,
) -> None:
    items = [_ITEM_BUILDERS[client_attr]("widget_a")]
    client = _CountingListClient(**{client_attr: items})
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    _patch_context(monkeypatch, make_principal(subject="alice"), active_backend=None)

    first = await getattr(provider, method_name)()
    second = await getattr(provider, method_name)()

    # fastmcp's fetch wraps each raw mcp_types item into its Proxy* domain
    # object (ProxyTool/ProxyResource/etc), so compare by name rather than
    # full equality against the raw items passed into the client double.
    assert [item.name for item in first] == ["widget_a"]
    assert [item.name for item in second] == ["widget_a"]
    assert client.call_count == 1


@pytest.mark.parametrize(("method_name", "client_attr"), _LIST_KIND_CASES)
async def test_list_ttl_expiry_refetches_every_kind(
    monkeypatch: pytest.MonkeyPatch,
    make_principal,
    method_name: str,
    client_attr: str,
) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(aggregator, "time", clock)
    items = [_ITEM_BUILDERS[client_attr]("widget_a")]
    client = _CountingListClient(**{client_attr: items})
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=100.0,
    )
    _patch_context(monkeypatch, make_principal(subject="alice"), active_backend=None)

    await getattr(provider, method_name)()
    clock.advance(50.0)
    await getattr(provider, method_name)()
    assert client.call_count == 1  # still within TTL

    clock.advance(51.0)  # total 101s elapsed since the first fetch
    await getattr(provider, method_name)()
    assert client.call_count == 2


@pytest.mark.parametrize(("method_name", "client_attr"), _LIST_KIND_CASES)
async def test_list_single_flight_concurrent_calls_one_upstream_listing_every_kind(
    monkeypatch: pytest.MonkeyPatch,
    make_principal,
    method_name: str,
    client_attr: str,
) -> None:
    release = asyncio.Event()
    items = [_ITEM_BUILDERS[client_attr]("widget_a")]
    client = _CountingListClient(wait_for=release, **{client_attr: items})
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    _patch_context(monkeypatch, make_principal(subject="alice"), active_backend=None)

    tasks = [asyncio.create_task(getattr(provider, method_name)()) for _ in range(5)]
    await asyncio.sleep(0)  # let every task reach the (shared) upstream call
    assert client.call_count == 1  # single-flight: one in-flight listing
    release.set()
    results = await asyncio.gather(*tasks)

    assert client.call_count == 1
    for result in results:
        assert [item.name for item in result] == ["widget_a"]


async def test_invalidate_subject_drops_every_kind_not_just_tools(
    monkeypatch: pytest.MonkeyPatch, make_principal
) -> None:
    client = _CountingListClient(
        tools=[_tool("widget_a")],
        resources=[_resource("r1")],
        prompts=[_prompt("p1")],
    )
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    _patch_context(monkeypatch, make_principal(subject="alice"), active_backend=None)
    await provider._list_tools()
    await provider._list_resources()
    await provider._list_prompts()
    assert client.call_count == 3

    provider.invalidate_subject("alice")

    await provider._list_tools()
    await provider._list_resources()
    await provider._list_prompts()

    assert client.call_count == 6  # every kind was dropped, all refetched


async def test_list_cache_bypass_logs_debug_event_when_no_principal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _CountingListClient(resources=[_resource("r1")])
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )
    _patch_context(monkeypatch, None, active_backend=None)

    with structlog.testing.capture_logs() as logs:
        await provider._list_resources()

    bypass_logs = [
        entry for entry in logs if entry["event"] == "aggregator.list_cache_bypass"
    ]
    assert len(bypass_logs) == 1
    assert bypass_logs[0]["service"] == "example"
    assert bypass_logs[0]["kind"] == "resources"
    assert bypass_logs[0]["reason"] == "no_principal"


async def test_list_cache_bypass_logs_debug_event_when_no_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``_patch_context`` here at all -- ``get_context()`` runs for real
    outside of any active fastmcp request and raises ``RuntimeError``,
    exercising the other bypass reason."""
    client = _CountingListClient(prompts=[_prompt("p1")])
    registry = ServiceRegistry()
    registry.register(_spec())
    provider = aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=EntitlementPolicy(),
        cache_ttl=300.0,
    )

    with structlog.testing.capture_logs() as logs:
        await provider._list_prompts()

    bypass_logs = [
        entry for entry in logs if entry["event"] == "aggregator.list_cache_bypass"
    ]
    assert len(bypass_logs) == 1
    assert bypass_logs[0]["service"] == "example"
    assert bypass_logs[0]["kind"] == "prompts"
    assert bypass_logs[0]["reason"] == "no_context"


# ---------------------------------------------------------------------------
# x509 branch: broker-issued identity JWT injection (issue #112)
# ---------------------------------------------------------------------------


async def test_client_factory_x509_injects_broker_identity_jwt(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_context(monkeypatch, make_principal(subject="sub-abc"))
    issuer = _make_issuer()
    spec = _spec(auth_type="x509")
    # A linked provider registered for this target -- the not-linked gate
    # in the factory (mirroring _bearer_factory's) runs before minting, so
    # an authorized-call test that only cares about JWT injection needs a
    # linked provider on record for the resolve()/is_linked() check to pass.
    registry = CredentialRegistry()
    registry.register(spec.name, _FakeProvider(linked=True))

    client = await _make_client_factory(
        spec, registry, settings, _OPEN_POLICY, broker_token_issuer=issuer
    )()

    auth = client.transport.headers["Authorization"]
    assert auth.startswith("Bearer ")
    claims = issuer.verify(auth.removeprefix("Bearer "))
    assert claims is not None
    assert claims["sub"] == "sub-abc"
    assert claims["aud"] == "example"


async def test_client_factory_x509_token_carries_the_calls_request_id_as_rid(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The backend redeems with this token, and its redeem audit line names
    ``rid`` as the parent request, joining the release to this tool call."""
    _patch_context(monkeypatch, make_principal(subject="sub-abc"))
    bind_new_request_id()
    issuer = _make_issuer()
    spec = _spec(auth_type="x509")
    registry = CredentialRegistry()
    registry.register(spec.name, _FakeProvider(linked=True))

    client = await _make_client_factory(
        spec, registry, settings, _OPEN_POLICY, broker_token_issuer=issuer
    )()

    claims = issuer.verify(
        client.transport.headers["Authorization"].removeprefix("Bearer ")
    )
    assert claims is not None
    assert claims["rid"] == structlog.contextvars.get_contextvars()["request_id"]


async def test_resolve_list_time_credential_token_carries_the_request_id_as_rid(
    settings: Any, make_principal
) -> None:
    bind_new_request_id()
    issuer = _make_issuer()
    spec = _spec(name="ami_service", auth_type="x509", audience="ami-mcp")

    headers, _, _ = await resolve_list_time_credential(
        spec,
        CredentialRegistry(),
        make_principal(subject="sub-abc"),
        broker_token_issuer=issuer,
    )

    assert headers is not None
    claims = issuer.verify(headers["Authorization"].removeprefix("Bearer "))
    assert claims is not None
    assert claims["rid"] == structlog.contextvars.get_contextvars()["request_id"]


@pytest.mark.parametrize(
    ("auth_type", "service_name", "audience"),
    [("x509", "ami_service", "ami-mcp"), ("krb5", "krb5_service", "krb5-mcp")],
)
async def test_client_factory_call_time_aud_uses_effective_audience(
    settings: Any,
    make_principal,
    monkeypatch: pytest.MonkeyPatch,
    auth_type: str,
    service_name: str,
    audience: str,
) -> None:
    """When a service's name and audience diverge (issue #257), the call-time
    x509 or krb5 mint stamps the backend's `audience`, NOT the (differing)
    `name` -- so a service can be renamed without moving the aud every backend
    validates."""
    _patch_context(monkeypatch, make_principal(subject="sub-abc"))
    issuer = _make_issuer()
    spec = _spec(name=service_name, auth_type=auth_type, audience=audience)
    registry = CredentialRegistry()
    registry.register(spec.name, _FakeProvider(linked=True))

    client = await _make_client_factory(
        spec, registry, settings, _OPEN_POLICY, broker_token_issuer=issuer
    )()

    claims = issuer.verify(
        client.transport.headers["Authorization"].removeprefix("Bearer ")
    )
    assert claims is not None
    assert claims["aud"] == audience


@pytest.mark.parametrize("auth_type", ["x509", "krb5", "servicex"])
def test_client_factory_for_identity_token_service_requires_issuer(
    settings: Any, auth_type: str
) -> None:
    """An x509/krb5/servicex service can only be served with a signing key (boot validation guarantees one), so building its factory without one is a wiring bug reported at construction."""
    spec = _spec(auth_type=auth_type)

    with pytest.raises(RuntimeError, match="signing key") as excinfo:
        _make_client_factory(spec, CredentialRegistry(), settings, _OPEN_POLICY)

    assert spec.name in str(excinfo.value)


@pytest.mark.parametrize("auth_type", ["x509", "krb5", "servicex"])
async def test_resolve_list_time_credential_for_identity_token_service_requires_issuer(
    make_principal, auth_type: str
) -> None:
    spec = _spec(auth_type=auth_type)

    with pytest.raises(RuntimeError, match="signing key"):
        await resolve_list_time_credential(
            spec, CredentialRegistry(), make_principal(subject="sub-abc")
        )


async def test_client_factory_x509_not_linked_raises_friendly_error(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The x509 branch gets the same not-linked gate _bearer_factory already
    has (minting a broker identity token unconditionally would let the
    backend's own redeem call 404 instead) -- an unlinked x509
    caller must be told to link, at the broker, before any token is minted."""
    _patch_context(monkeypatch, make_principal(subject="sub-abc"))
    issuer = _make_issuer()
    spec = _spec(auth_type="x509")
    provider = _FakeProvider(linked=False)
    registry = CredentialRegistry()
    registry.register(spec.name, provider)

    with pytest.raises(ToolError, match="not linked") as excinfo:
        await _make_client_factory(
            spec, registry, settings, _OPEN_POLICY, broker_token_issuer=issuer
        )()

    # Same close-the-loop requirement as the bearer branch's not-linked
    # error (issue #153) -- and also names af_link_identity so the
    # caller doesn't have to guess it exists.
    assert LIST_IDENTITIES_TOOL_NAME in str(excinfo.value)
    assert LIST_MCP_SERVERS_TOOL_NAME in str(excinfo.value)
    assert "af_link_identity" in str(excinfo.value)


async def test_client_factory_x509_not_linked_names_portal_deep_link(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The not-linked error's portal URL deep-links straight to this
    provider's card (point 4 of the design), using target_to_alias's
    backend-name -> identity-provider-alias join -- the same URL format
    af_link_identity itself returns."""
    _patch_context(monkeypatch, make_principal(subject="sub-abc"))
    issuer = _make_issuer()
    spec = _spec(auth_type="x509")
    registry = CredentialRegistry()
    registry.register(spec.name, _FakeProvider(linked=False))

    with pytest.raises(ToolError) as excinfo:
        await _make_client_factory(
            spec,
            registry,
            settings,
            _OPEN_POLICY,
            broker_token_issuer=issuer,
            target_to_alias={spec.name: "x509"},
        )()

    portal = settings.portal_url.rstrip("/")
    assert f"{portal}/identities#identity-card-x509" in str(excinfo.value)


@pytest.mark.parametrize("auth_type", ["x509", "krb5"])
async def test_client_factory_broker_token_list_time_injects_header_best_effort(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch, auth_type: str
) -> None:
    _patch_context(monkeypatch, make_principal(subject="sub-abc"), active_backend=None)
    issuer = _make_issuer()
    spec = _spec(auth_type=auth_type)

    client = await _make_client_factory(
        spec, CredentialRegistry(), settings, _OPEN_POLICY, broker_token_issuer=issuer
    )()

    auth = client.transport.headers["Authorization"]
    assert auth.startswith("Bearer ")
    claims = issuer.verify(auth.removeprefix("Bearer "))
    assert claims is not None
    assert claims["sub"] == "sub-abc"


_MINT_AND_INJECT_AUTH_TYPES = ["x509", "krb5", "servicex"]


@pytest.mark.parametrize("auth_type", _MINT_AND_INJECT_AUTH_TYPES)
async def test_client_factory_mint_and_inject_list_time_linked_injects_header(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch, auth_type: str
) -> None:
    ctx = _patch_context(
        monkeypatch, make_principal(subject="sub-abc"), active_backend=None
    )
    spec = _spec(auth_type=auth_type)
    registry = CredentialRegistry()
    registry.register(spec.name, _FakeProvider(linked=True))

    client = await _make_client_factory(
        spec,
        registry,
        settings,
        _OPEN_POLICY,
        broker_token_issuer=_make_issuer(),
    )()

    assert client.transport.headers["Authorization"].startswith("Bearer ")
    assert ctx.recorded_state[f"__list_credential_status__:{spec.name}"] == (True, None)


@pytest.mark.parametrize("auth_type", _MINT_AND_INJECT_AUTH_TYPES)
async def test_client_factory_mint_and_inject_list_time_unlinked_builds_no_client(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch, auth_type: str
) -> None:
    """A caller who has not linked the credential gets no client at all, so
    nothing is minted and the backend is never contacted."""
    _patch_context(monkeypatch, make_principal(subject="sub-abc"), active_backend=None)
    spec = _spec(auth_type=auth_type)
    registry = CredentialRegistry()
    registry.register(spec.name, _FakeProvider(linked=False))
    issuer = _make_issuer()

    def _fail_mint(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no identity token may be minted for an unlinked caller")

    monkeypatch.setattr(issuer, "mint", _fail_mint)

    with pytest.raises(NotLinkedForListingError):
        await _make_client_factory(
            spec, registry, settings, _OPEN_POLICY, broker_token_issuer=issuer
        )()


@pytest.mark.parametrize("auth_type", _MINT_AND_INJECT_AUTH_TYPES)
async def test_client_factory_mint_and_inject_list_time_unresolved_provider_connects_bare_of_linkage(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch, auth_type: str
) -> None:
    """A provider that does not resolve is a platform misconfiguration
    reported elsewhere; the list-time branch behaves as it does for any
    entitled caller (identity header attached)."""
    _patch_context(monkeypatch, make_principal(subject="sub-abc"), active_backend=None)

    client = await _make_client_factory(
        _spec(auth_type=auth_type),
        CredentialRegistry(),
        settings,
        _OPEN_POLICY,
        broker_token_issuer=_make_issuer(),
    )()

    assert client.transport.headers["Authorization"].startswith("Bearer ")


@pytest.mark.parametrize("auth_type", _MINT_AND_INJECT_AUTH_TYPES)
async def test_resolve_list_time_credential_mint_and_inject_linked_returns_header(
    make_principal, auth_type: str
) -> None:
    spec = _spec(auth_type=auth_type)
    registry = CredentialRegistry()
    registry.register(spec.name, _FakeProvider(linked=True))

    headers, skip_reason, _ = await resolve_list_time_credential(
        spec,
        registry,
        make_principal(subject="sub-abc"),
        broker_token_issuer=_make_issuer(),
    )

    assert headers is not None
    assert skip_reason is None


@pytest.mark.parametrize("auth_type", _MINT_AND_INJECT_AUTH_TYPES)
async def test_resolve_list_time_credential_mint_and_inject_unlinked_raises(
    make_principal, auth_type: str
) -> None:
    """The /v1 per-service listing must agree with the /mcp listing: an
    unlinked caller is turned away before any token is minted."""
    spec = _spec(auth_type=auth_type)
    registry = CredentialRegistry()
    registry.register(spec.name, _FakeProvider(linked=False))

    with pytest.raises(NotLinkedForListingError):
        await resolve_list_time_credential(
            spec,
            registry,
            make_principal(subject="sub-abc"),
            broker_token_issuer=_make_issuer(),
        )


async def test_client_factory_x509_list_time_aud_uses_effective_audience(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list-time x509 factory mint honors the audience/name split too
    (issue #257), so a portal/tools-list connection presents the same aud the
    call-time mint does."""
    _patch_context(monkeypatch, make_principal(subject="sub-abc"), active_backend=None)
    issuer = _make_issuer()
    spec = _spec(name="ami_service", auth_type="x509", audience="ami-mcp")

    client = await _make_client_factory(
        spec, CredentialRegistry(), settings, _OPEN_POLICY, broker_token_issuer=issuer
    )()

    claims = issuer.verify(
        client.transport.headers["Authorization"].removeprefix("Bearer ")
    )
    assert claims is not None
    assert claims["aud"] == "ami-mcp"


async def test_resolve_list_time_credential_x509_aud_uses_effective_audience(
    settings: Any, make_principal
) -> None:
    """The /v1 catalog list path (resolve_list_time_credential) mints the same
    audience-split aud as the aggregator's own factories (issue #257) -- the two
    list-time code paths must never disagree on the token they present."""
    issuer = _make_issuer()
    spec = _spec(name="ami_service", auth_type="x509", audience="ami-mcp")

    headers, skip_reason, _ = await resolve_list_time_credential(
        spec,
        CredentialRegistry(),
        make_principal(subject="sub-abc"),
        broker_token_issuer=issuer,
    )

    assert skip_reason is None
    assert headers is not None
    claims = issuer.verify(headers["Authorization"].removeprefix("Bearer "))
    assert claims is not None
    assert claims["aud"] == "ami-mcp"


async def test_resolve_list_time_credential_krb5_mints_not_provider_issue(
    settings: Any, make_principal
) -> None:
    """resolve_list_time_credential's krb5 handling must mirror x509's --
    mint-and-inject an AF Broker Identity Token, never call provider.issue()
    -- the same invariant _make_client_factory's _krb5_factory list-time
    branch enforces (see
    test_client_factory_krb5_injects_broker_identity_jwt_not_provider_issue).
    Without a dedicated krb5 branch here, this falls through to
    resolve_list_time_headers, which calls provider.issue() directly --
    exactly what the auth_type=krb5 design (backend redeems the ticket
    itself via POST /v1/credentials/krb5/redeem) exists to prevent."""
    issuer = _make_issuer()
    spec = _spec(name="krb5_service", auth_type="krb5", audience="krb5-mcp")
    provider = _FakeProvider(linked=True)
    registry = CredentialRegistry()
    registry.register(spec.name, provider)

    headers, skip_reason, _ = await resolve_list_time_credential(
        spec,
        registry,
        make_principal(subject="sub-abc"),
        broker_token_issuer=issuer,
    )

    assert skip_reason is None
    assert headers is not None
    claims = issuer.verify(headers["Authorization"].removeprefix("Bearer "))
    assert claims is not None
    assert claims["sub"] == "sub-abc"
    assert claims["aud"] == "krb5-mcp"
    assert provider.issue_calls == []


# ---------------------------------------------------------------------------
# krb5 branch: broker-issued identity JWT injection, mirroring x509's
# "mint and inject, let the backend redeem separately" behavior (this plan's
# Task 2 adds POST /v1/credentials/krb5/redeem as that separate redeem call) --
# NOT the bearer branch's "mint via provider.issue() and inject that
# credential directly".
# ---------------------------------------------------------------------------


async def test_client_factory_krb5_injects_broker_identity_jwt_not_provider_issue(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The krb5 branch mints and injects an AF Broker Identity Token the same
    way x509 does -- it must NEVER call provider.issue() itself, since Task 2's
    POST /v1/credentials/krb5/redeem is what the *backend* calls to fetch the
    actual ticket (unlike the generic bearer branch, which mints a credential
    directly via provider.issue() and injects that)."""
    _patch_context(monkeypatch, make_principal(subject="sub-abc"))
    issuer = _make_issuer()
    spec = _spec(auth_type="krb5")
    provider = _FakeProvider(linked=True)
    registry = CredentialRegistry()
    registry.register(spec.name, provider)

    client = await _make_client_factory(
        spec, registry, settings, _OPEN_POLICY, broker_token_issuer=issuer
    )()

    auth = client.transport.headers["Authorization"]
    assert auth.startswith("Bearer ")
    claims = issuer.verify(auth.removeprefix("Bearer "))
    assert claims is not None
    assert claims["sub"] == "sub-abc"
    assert claims["aud"] == "example"
    assert provider.issue_calls == []


async def test_client_factory_krb5_not_linked_raises_friendly_error(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same not-linked gate x509/_bearer_factory already have -- an unlinked
    krb5 caller must be told to link, at the broker, before any token is
    minted."""
    _patch_context(monkeypatch, make_principal(subject="sub-abc"))
    issuer = _make_issuer()
    spec = _spec(auth_type="krb5")
    provider = _FakeProvider(linked=False)
    registry = CredentialRegistry()
    registry.register(spec.name, provider)

    with pytest.raises(ToolError, match="not linked") as excinfo:
        await _make_client_factory(
            spec, registry, settings, _OPEN_POLICY, broker_token_issuer=issuer
        )()

    assert LIST_IDENTITIES_TOOL_NAME in str(excinfo.value)
    assert LIST_MCP_SERVERS_TOOL_NAME in str(excinfo.value)
    assert "af_link_identity" in str(excinfo.value)
    assert provider.issue_calls == []


# ---------------------------------------------------------------------------
# _require_linked: raises an ActionRequiredError carrying the plain text every
# client receives, plus the portal link and prompt a multi-round-trip client
# is shown instead (see mcp/input_required.py and test_mcp_input_required.py).
# ---------------------------------------------------------------------------


async def test_require_linked_returns_without_context_when_already_linked(
    settings: Any, make_principal
) -> None:
    """The common case -- is_linked() short-circuits before _require_linked
    ever touches the request context, so this path doesn't even need
    get_context() patched."""
    provider = _FakeProvider(linked=True)
    spec = _spec()

    result = await _require_linked(provider, make_principal(), spec, settings, None)

    assert result is None
    assert provider.issue_calls == []


async def test_require_linked_raises_action_required_with_the_portal_link(
    settings: Any, make_principal
) -> None:
    provider = _FakeProvider(linked=False)
    spec = _spec()

    with pytest.raises(ActionRequiredError, match="not linked") as excinfo:
        await _require_linked(provider, make_principal(), spec, settings, None)

    portal = settings.portal_url.rstrip("/")
    assert excinfo.value.kind == ACTION_LINK
    assert excinfo.value.url == f"{portal}/identities"
    assert excinfo.value.url in str(excinfo.value)
    assert excinfo.value.url in excinfo.value.prompt


async def test_require_linked_prompt_names_display_name_and_portal_card(
    settings: Any, make_principal
) -> None:
    """The prompt names the identity provider's configured display_name (the
    same text af_list_identities/af_link_identity show) and deep-links to that
    provider's portal card."""
    provider = _FakeProvider(linked=False)
    spec = _spec()
    configs = {
        "x509": BrokerIssuedProviderConfig(
            alias="x509", display_name="Grid Certificate"
        )
    }

    with pytest.raises(ActionRequiredError) as excinfo:
        await _require_linked(
            provider,
            make_principal(),
            spec,
            settings,
            {spec.name: "x509"},
            configs,
        )

    assert "Grid Certificate" in excinfo.value.prompt
    portal = settings.portal_url.rstrip("/")
    assert f"{portal}/identities#identity-card-x509" in excinfo.value.prompt


# A caller whose provider holds a credential that a backend rejected is told
# to re-link, with the catalog's wording, not that the identity is not linked.


async def test_require_linked_rejected_credential_says_relink(
    settings: Any, make_principal
) -> None:
    provider = _FakeProvider(linked=False, rejected=True)
    spec = _spec()

    with pytest.raises(ActionRequiredError) as excinfo:
        await _require_linked(provider, make_principal(), spec, settings, None)

    assert excinfo.value.kind == ACTION_RELINK
    assert RELINK_DETAIL in str(excinfo.value)
    assert "not linked" not in str(excinfo.value)
    assert f"{settings.portal_url.rstrip('/')}/identities" in str(excinfo.value)
    assert "rejected" in excinfo.value.prompt


async def test_client_factory_bearer_call_with_rejected_credential_says_relink(
    settings: Any, make_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_context(monkeypatch, make_principal())
    spec = _spec(auth_type="bearer")
    provider = _FakeProvider(linked=False, rejected=True)
    registry = CredentialRegistry()
    registry.register(spec.name, provider)

    with pytest.raises(ToolError) as excinfo:
        await _make_client_factory(spec, registry, settings, _OPEN_POLICY)()

    assert RELINK_DETAIL in str(excinfo.value)
    assert provider.issue_calls == []


async def test_require_linked_expired_credential_says_expired_relink(
    settings: Any, make_principal
) -> None:
    """A link that ran out is re-linked, and the caller is told it expired --
    not that it was never linked, nor that it was rejected."""
    provider = _FakeProvider(linked=False, expired=True)
    spec = _spec()

    with pytest.raises(ActionRequiredError) as excinfo:
        await _require_linked(provider, make_principal(), spec, settings, None)

    assert excinfo.value.kind == ACTION_RELINK
    assert EXPIRED_DETAIL in str(excinfo.value)
    assert "not linked" not in str(excinfo.value)
    assert "rejected" not in str(excinfo.value)
    assert "expired" in excinfo.value.prompt


async def test_require_linked_rejected_wins_over_expired(
    settings: Any, make_principal
) -> None:
    provider = _FakeProvider(linked=False, rejected=True, expired=True)

    with pytest.raises(ActionRequiredError) as excinfo:
        await _require_linked(provider, make_principal(), _spec(), settings, None)

    assert RELINK_DETAIL in str(excinfo.value)


class TestClassifyFailureUnavailable:
    """issue #280 / B.3: an error code or message alone never makes a failure
    "timeout" -- only a client-side timeout exception in its chain does (see
    ``TestClassifyFailureTimeout``). Every case below has none, so each is
    "unavailable", including an ``McpError`` whose message mentions a
    timeout."""

    def test_mcp_error_is_unavailable(self) -> None:
        exc = _mcp_error(
            httpx2.codes.INTERNAL_SERVER_ERROR,
            "Timed out while waiting for response to CallToolRequest. Waited 30.0 seconds.",
        )
        assert classify_failure(exc, injected=False, skip_reason=None) == "unavailable"

    def test_mcp_error_other_code_is_also_unavailable(self) -> None:
        exc = _mcp_error(httpx2.codes.INTERNAL_SERVER_ERROR, "boom")
        assert classify_failure(exc, injected=False, skip_reason=None) == "unavailable"

    def test_connect_error_is_unavailable(self) -> None:
        exc = httpx2.ConnectError("connection refused")
        assert classify_failure(exc, injected=False, skip_reason=None) == "unavailable"

    def test_mcp_error_wrapped_in_exception_group_is_still_unavailable(self) -> None:
        """Mirrors the existing 401-in-a-BaseExceptionGroup coverage this
        function already has -- fastmcp's client runs I/O in anyio task
        groups, so the McpError can arrive wrapped."""
        exc = BaseExceptionGroup(
            "unhandled",
            [_mcp_error(httpx2.codes.INTERNAL_SERVER_ERROR, "boom")],
        )
        assert classify_failure(exc, injected=False, skip_reason=None) == "unavailable"

    def test_skip_reason_still_takes_priority(self) -> None:
        """A deliberately-skipped credential mint is the precise reason
        regardless of what the resulting uncredentialed connection raised --
        same rule the docstring already states for "unavailable"."""
        exc = _mcp_error(httpx2.codes.INTERNAL_SERVER_ERROR, "boom")
        assert (
            classify_failure(exc, injected=False, skip_reason="not_linked")
            == "not_linked"
        )


class TestClassifyFailureChainedWrapping:
    """fastmcp v4 wraps a proxy transport failure as a plain chained
    exception (``raise _proxy_upstream_error(error) from error``), not a
    ``BaseExceptionGroup`` like fastmcp's client I/O failures --
    ``_iter_leaf_exceptions`` must walk ``__cause__``/``__context__`` too, or
    a 401 (or any other leaf classification cares about) reachable only via
    a chain stays invisible to ``classify_failure``. These tests build the
    chained shape directly rather than depending on a real v4 proxy call, so
    they pass on fastmcp 3.4.7 as well as v4, and are the regression guard
    for the real thing."""

    def test_401_reachable_only_via_cause_chain_is_detected(self) -> None:
        request = httpx2.Request("GET", "http://example.invalid")
        response = httpx2.Response(401, request=request)
        inner = httpx2.HTTPStatusError(
            "unauthorized", request=request, response=response
        )
        outer = RuntimeError("proxy upstream error")
        outer.__cause__ = inner
        assert (
            classify_failure(outer, injected=True, skip_reason=None) == "unauthorized"
        )

    def test_401_reachable_only_via_context_chain_is_detected(self) -> None:
        """``__context__`` (an implicit "while handling this, another
        exception occurred"), not just ``__cause__`` (an explicit ``raise
        ... from err``) -- ``_iter_leaf_exceptions`` must walk whichever one
        is actually set."""
        request = httpx2.Request("GET", "http://example.invalid")
        response = httpx2.Response(401, request=request)
        inner = httpx2.HTTPStatusError(
            "unauthorized", request=request, response=response
        )
        outer = RuntimeError("proxy upstream error")
        outer.__context__ = inner
        assert (
            classify_failure(outer, injected=True, skip_reason=None) == "unauthorized"
        )

    def test_uninjected_401_via_chain_stays_unavailable(self) -> None:
        """Same chain shape, but no credential was injected for this
        attempt -- must stay "unavailable", not "unauthorized" (a stored
        credential can't have been rejected if none was ever sent)."""
        request = httpx2.Request("GET", "http://example.invalid")
        response = httpx2.Response(401, request=request)
        inner = httpx2.HTTPStatusError(
            "unauthorized", request=request, response=response
        )
        outer = RuntimeError("proxy upstream error")
        outer.__cause__ = inner
        assert (
            classify_failure(outer, injected=False, skip_reason=None) == "unavailable"
        )


def _raise_sdk_request_timeout() -> McpError:
    """Return the error the mcp SDK raises when a request outlives its read timeout.

    ``JSONRPCDispatcher`` raises ``MCPError(REQUEST_TIMEOUT) from None``
    inside its ``except TimeoutError`` block, so the ``TimeoutError`` stays on
    ``__context__`` (``__cause__`` is ``None``). Built by really raising it,
    so Python sets the chain exactly as it does there.
    """

    def _time_out() -> None:
        raise TimeoutError

    try:
        try:
            _time_out()
        except TimeoutError:
            raise McpError(REQUEST_TIMEOUT, "Request 'tools/list' timed out") from None
    except McpError as exc:
        return exc


class TestClassifyFailureTimeout:
    """issue #589: a client-side timeout anywhere in the failure's chain is
    "timeout". fastmcp v4 and mcp SDK v2 keep the original exception on the
    chain they raise (``__cause__`` for fastmcp's proxy normalisation,
    ``__context__`` for the SDK's request timeout), so classification walks
    the chain rather than matching an error code."""

    def test_sdk_request_timeout_with_timeout_error_on_context(self) -> None:
        exc = _raise_sdk_request_timeout()
        assert exc.__cause__ is None
        assert isinstance(exc.__context__, TimeoutError)
        assert classify_failure(exc, injected=False, skip_reason=None) == "timeout"

    def test_proxy_normalised_error_with_timeout_error_on_cause(self) -> None:
        """fastmcp's ``_proxy_upstream_error(error) from error`` shape."""
        outer = McpError(INTERNAL_ERROR, "Client failed to connect")
        outer.__cause__ = TimeoutError()
        assert classify_failure(outer, injected=False, skip_reason=None) == "timeout"

    @pytest.mark.parametrize(
        "timeout_exc",
        [
            httpx2.ConnectTimeout("connect timed out"),
            httpx2.ReadTimeout("read timed out"),
            httpx2.WriteTimeout("write timed out"),
            httpx2.PoolTimeout("pool timed out"),
        ],
        ids=["connect", "read", "write", "pool"],
    )
    def test_httpx2_timeout_on_cause(self, timeout_exc: Exception) -> None:
        """httpx2's timeouts are not ``TimeoutError`` subclasses, so they are
        matched on their own base class."""
        assert not isinstance(timeout_exc, TimeoutError)
        outer = McpError(INTERNAL_ERROR, "Client failed to connect")
        outer.__cause__ = timeout_exc
        assert classify_failure(outer, injected=False, skip_reason=None) == "timeout"

    def test_httpx2_timeout_inside_exception_group_on_context(self) -> None:
        """fastmcp's client re-raises a group's leaf from inside its handler,
        so the group (and the timeout leaf in it) sits on ``__context__``."""
        outer = McpError(INTERNAL_ERROR, "Client failed to connect")
        outer.__context__ = BaseExceptionGroup(
            "unhandled errors in a TaskGroup",
            [httpx2.ConnectTimeout("connect timed out")],
        )
        assert classify_failure(outer, injected=False, skip_reason=None) == "timeout"

    def test_non_timeout_transport_error_on_cause_stays_unavailable(self) -> None:
        outer = McpError(INTERNAL_ERROR, "Client failed to connect")
        outer.__cause__ = httpx2.ConnectError("connection refused")
        assert (
            classify_failure(outer, injected=False, skip_reason=None) == "unavailable"
        )

    def test_cyclic_chain_without_timeout_terminates_as_unavailable(self) -> None:
        first = RuntimeError("first")
        second = RuntimeError("second")
        first.__cause__ = second
        second.__cause__ = first
        assert (
            classify_failure(first, injected=False, skip_reason=None) == "unavailable"
        )

    def test_cyclic_chain_with_timeout_terminates_as_timeout(self) -> None:
        first = RuntimeError("first")
        second = RuntimeError("second")
        timeout = TimeoutError()
        first.__cause__ = second
        second.__cause__ = timeout
        timeout.__context__ = first
        assert classify_failure(first, injected=False, skip_reason=None) == "timeout"

    def test_skip_reason_takes_priority_over_timeout(self) -> None:
        assert (
            classify_failure(
                _raise_sdk_request_timeout(), injected=False, skip_reason="not_linked"
            )
            == "not_linked"
        )

    def test_injected_401_takes_priority_over_timeout(self) -> None:
        request = httpx2.Request("GET", "http://example.invalid")
        response = httpx2.Response(401, request=request)
        group = BaseExceptionGroup(
            "unhandled",
            [
                httpx2.HTTPStatusError(
                    "unauthorized", request=request, response=response
                ),
                TimeoutError(),
            ],
        )
        assert (
            classify_failure(group, injected=True, skip_reason=None) == "unauthorized"
        )


async def test_observable_proxy_provider_method_not_found_is_empty_not_a_failure() -> (
    None
):
    """A backend whose tools/list itself raises ``McpError(METHOD_NOT_FOUND)``
    (e.g. it declares no tools at all) is treated as "zero tools", not a
    listing failure: fastmcp's ``ProxyProvider._list_tools()`` already
    catches exactly this code and returns an empty list rather than raising.

    Verified against the fastmcp 3.4.7 source, this behavior predates
    mcp SDK v2/fastmcp v4 rather than being introduced by them. Pinning it
    regardless: no exception ever reaches
    ``_ObservableProxyProvider`` for this case, so ``record_list_failure``
    must never fire and any recorded failure must still clear,
    identically under either SDK version."""
    registry = ServiceRegistry()
    registry.register(_spec())
    await registry.record_list_failure("example", "unavailable", "alice")

    class _FakeClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def list_tools(self) -> list[Any]:
            raise _mcp_error(METHOD_NOT_FOUND, "Method not found")

    provider = aggregator._ObservableProxyProvider(
        "example", _FakeClient, registry=registry, policy=EntitlementPolicy()
    )

    tools = await provider._list_tools()

    assert tools == []
    assert await registry.recent_list_failure("example", "alice") is None


# ---------------------------------------------------------------------------
# Resources, resource templates and prompts (issue #600): the provider lists
# them only to a caller who holds the service's default permission -- the
# same rule AuthorizationMiddleware applies to reading them -- and records
# itself as the owner of a component it resolves, so the middleware can tell
# which service a URI or prompt name belongs to.
# ---------------------------------------------------------------------------

_COMPONENT_POLICY = EntitlementPolicy(
    group_permissions={
        "atlas": ["read_monitoring"],
        "af-admins": ["manage_jobs"],
    }
)

_COMPONENT_LIST_CASES = [
    ("list_resources", "resources"),
    ("list_resource_templates", "resource_templates"),
    ("list_prompts", "prompts"),
]


def _component_provider(
    client: _CountingListClient, required_permission: Any
) -> aggregator._ObservableProxyProvider:
    registry = ServiceRegistry()
    registry.register(_spec(required_permission=required_permission))
    return aggregator._ObservableProxyProvider(
        "example",
        lambda: client,
        registry=registry,
        policy=_COMPONENT_POLICY,
        cache_ttl=300.0,
    )


@pytest.mark.parametrize(("method_name", "client_attr"), _COMPONENT_LIST_CASES)
@pytest.mark.parametrize(
    ("groups", "listed"),
    [
        # Holds only a per-tool permission of the dict form: not listed.
        (["atlas"], False),
        # Holds the dict form's __default__: listed.
        (["af-admins"], True),
    ],
)
async def test_components_listed_only_with_the_default_permission(
    monkeypatch: pytest.MonkeyPatch,
    make_principal,
    method_name: str,
    client_attr: str,
    groups: list[str],
    listed: bool,
) -> None:
    client = _CountingListClient(**{client_attr: [_ITEM_BUILDERS[client_attr]("x")]})
    provider = _component_provider(
        client, {"__default__": "manage_jobs", "query_jobs": "read_monitoring"}
    )
    _patch_context(monkeypatch, make_principal(groups=groups), active_backend=None)

    items = await getattr(provider, method_name)()

    assert len(items) == (1 if listed else 0)
    # A caller who may not read the components costs no backend request.
    assert client.call_count == (1 if listed else 0)


@pytest.mark.parametrize(("method_name", "client_attr"), _COMPONENT_LIST_CASES)
async def test_components_of_a_dict_form_without_default_are_never_listed(
    monkeypatch: pytest.MonkeyPatch, make_principal, method_name: str, client_attr: str
) -> None:
    client = _CountingListClient(**{client_attr: [_ITEM_BUILDERS[client_attr]("x")]})
    provider = _component_provider(client, {"query_jobs": "read_monitoring"})
    _patch_context(
        monkeypatch, make_principal(groups=["atlas", "af-admins"]), active_backend=None
    )

    assert await getattr(provider, method_name)() == []
    assert client.call_count == 0


@pytest.mark.parametrize(
    ("method_name", "client_attr", "listed"),
    [
        # __resource__ (read_monitoring, held by atlas) gates resources and
        # resource templates; prompts fall back to __default__ (manage_jobs).
        ("list_resources", "resources", True),
        ("list_resource_templates", "resource_templates", True),
        ("list_prompts", "prompts", False),
    ],
)
async def test_components_listed_with_their_kinds_own_permission(
    monkeypatch: pytest.MonkeyPatch,
    make_principal,
    method_name: str,
    client_attr: str,
    listed: bool,
) -> None:
    client = _CountingListClient(**{client_attr: [_ITEM_BUILDERS[client_attr]("x")]})
    provider = _component_provider(
        client, {"__default__": "manage_jobs", "__resource__": "read_monitoring"}
    )
    _patch_context(monkeypatch, make_principal(groups=["atlas"]), active_backend=None)

    items = await getattr(provider, method_name)()

    assert len(items) == (1 if listed else 0)
    assert client.call_count == (1 if listed else 0)


@pytest.mark.parametrize(
    ("lookup", "client_attr", "found", "missing"),
    [
        ("_get_resource", "resources", "mem://x", "mem://nope"),
        ("_get_resource_template", "resource_templates", "mem://x/7", "nope://7"),
        ("_get_prompt", "prompts", "x", "nope"),
    ],
)
async def test_resolving_a_component_records_this_service_as_its_owner(
    monkeypatch: pytest.MonkeyPatch,
    make_principal,
    lookup: str,
    client_attr: str,
    found: str,
    missing: str,
) -> None:
    client = _CountingListClient(**{client_attr: [_ITEM_BUILDERS[client_attr]("x")]})
    provider = _component_provider(client, "manage_jobs")
    ctx = _patch_context(
        monkeypatch, make_principal(groups=["af-admins"]), active_backend=None
    )
    owners: set[str] = set()
    ctx.recorded_state[COMPONENT_OWNERS_STATE] = owners

    assert await getattr(provider, lookup)(missing) is None
    assert owners == set()

    assert await getattr(provider, lookup)(found) is not None
    assert owners == {"example"}


async def test_resolving_a_component_outside_an_owner_lookup_records_nothing(
    monkeypatch: pytest.MonkeyPatch, make_principal
) -> None:
    """fastmcp's own resolution inside call_next runs with no owner set in state; the lookup must not fail."""
    client = _CountingListClient(resources=[_resource("x")])
    provider = _component_provider(client, "manage_jobs")
    ctx = _patch_context(
        monkeypatch, make_principal(groups=["af-admins"]), active_backend=None
    )
    ctx.recorded_state[COMPONENT_OWNERS_STATE] = None

    assert await provider._get_resource("mem://x") is not None
