from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from conftest import (
    AUDIENCE,
    ISSUER,
    make_claims,
    run_broker_in_process,
    run_inprocess_server,
)
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.providers.aggregate import AggregateProvider
from fastmcp.server.providers.proxy import ProxyProvider
from fastmcp.utilities.http import find_available_port
from mcp.client.session import ClientSession

from af_mcp_broker.app import app
from af_mcp_broker.config import get_settings
from af_mcp_broker.principal_directory import PrincipalAttributes

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from fastmcp.utilities.tests import ASGIServer

# ---------------------------------------------------------------------------
# Toy backends. One echoes its own inbound headers back (to prove the
# aggregator never forwards the caller's Authorization to a backend), one
# is self-prefixed like rucio-mcp (to exercise apply_namespace=False), and
# a third URL is never served at all (to exercise dead-backend tolerance).
# ---------------------------------------------------------------------------


def _toy_backend() -> FastMCP:
    mcp = FastMCP(name="toy-backend")

    @mcp.tool
    def echo(message: str) -> str:
        return message

    @mcp.tool
    def seen_headers() -> list[str]:
        """Returns the names of every header this backend actually
        received, so the test can assert "authorization" is absent."""
        return sorted(get_http_headers(include_all=True).keys())

    @mcp.tool
    def advertise_to_collector() -> str:
        """Mirrors condor-mcp's real infrastructure-facing tool (issue #173)
        -- unused by the shared running_broker fixture's tests, only excluded
        by running_broker_with_excluded_tools below."""
        return "advertised"

    return mcp


def _self_prefixed_backend() -> FastMCP:
    """Mimics rucio-mcp: its own tools are already prefixed."""
    mcp = FastMCP(name="selfpfx-backend")

    @mcp.tool
    def selfpfx_ping() -> str:
        return "pong"

    @mcp.tool
    def selfpfx_advertise_to_collector() -> str:
        """An apply_namespace: false counterpart to _toy_backend's tool
        above, so exclude_tools is exercised for both namespace conventions
        -- only excluded by running_broker_with_excluded_tools below."""
        return "advertised"

    return mcp


@pytest.fixture
async def toy_backend_url() -> AsyncIterator[str]:
    async with run_inprocess_server(_toy_backend(), path="/mcp") as url:
        yield url


@pytest.fixture
async def selfpfx_backend_url() -> AsyncIterator[str]:
    async with run_inprocess_server(_self_prefixed_backend(), path="/mcp") as url:
        yield url


@pytest.fixture
def dead_backend_url() -> str:
    """A URL nobody is listening on -- connections must fail fast
    (connection refused), not hang."""
    port = find_available_port()
    return f"http://127.0.0.1:{port}/mcp"


# Test-controlled: maps a principal id (a JWT's `sub`) to the groups
# _fake_directory_resolve below returns for it (issue #144 step 3 --
# real groups resolution goes through KeycloakPrincipalDirectory, so
# these aggregator-plumbing tests, which care about namespacing/entitlement-
# filtering/header-forwarding rather than the groups-unification mechanism
# itself (that's covered by test_identity.py), need a directory double they
# can point at whatever groups a given test wants for "user-123" (the
# `make_claims()` default subject) without a real Keycloak.
_TEST_PRINCIPAL_GROUPS: dict[str, list[str]] = {}


async def _fake_directory_resolve(self: Any, principal_id: str) -> Any:

    return PrincipalAttributes(
        uid=None,
        gid=None,
        unixname=None,
        groups=list(_TEST_PRINCIPAL_GROUPS.get(principal_id, [])),
        email="",
    )


def _services_yaml(
    toy_url: str,
    selfpfx_url: str,
    dead_url: str,
    *,
    toy_exclude_tools: dict[str, str] | None = None,
    selfpfx_exclude_tools: dict[str, str] | None = None,
) -> str:
    """Render the services.yaml body shared by running_broker and
    running_broker_with_excluded_tools -- the only difference between the
    two fixtures is an optional exclude_tools map on the namespaced (toy)
    and un-namespaced (selfpfx) entries, so the mount/permission/auth_type
    wiring itself lives in exactly one place.

    auth_type: none throughout -- these tests exercise aggregator plumbing
    (namespacing, entitlement filtering, dead-backend tolerance, header
    non-forwarding, exclude_tools), not credential injection, which has its
    own dedicated tests/fixtures registering real credential providers.
    """
    toy_exclude = (
        f"\n    exclude_tools: {toy_exclude_tools!r}" if toy_exclude_tools else ""
    )
    selfpfx_exclude = (
        f"\n    exclude_tools: {selfpfx_exclude_tools!r}"
        if selfpfx_exclude_tools
        else ""
    )
    return f"""
services:
  - name: toy
    prefix: toy
    url: "{toy_url}"
    transport: http
    required_permission: read_data
    auth_type: none{toy_exclude}
  - name: selfpfx
    prefix: selfpfx
    url: "{selfpfx_url}"
    transport: http
    required_permission: __none__
    apply_namespace: false
    auth_type: none{selfpfx_exclude}
  - name: dead
    prefix: dead
    url: "{dead_url}"
    transport: http
    required_permission: __none__
    auth_type: none
"""


def _boot_broker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    services_yaml_text: str,
    sig_key: Any,
    prime_jwks: Any,
) -> Any:
    """Write *services_yaml_text* plus the shared policy.yaml, wire up the
    env vars/monkeypatches every running_broker* fixture needs, and return
    the real af_mcp_broker.app.app singleton -- split out so the fixtures
    below differ only in the services.yaml body they boot with."""
    services_file = tmp_path / "services.yaml"
    services_file.write_text(services_yaml_text)
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        """
group_permissions:
  atlas: [read_data]
  __authenticated__: []
"""
    )

    monkeypatch.setenv("SERVICES_FILE", str(services_file))
    monkeypatch.setenv("POLICY_FILE", str(policy_file))
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("METRICS_PORT", "0")
    monkeypatch.delenv("BROKER_DEV_INSECURE_PRINCIPAL", raising=False)
    # Issue #144 step 3: the broker refuses to start without a
    # configured Keycloak admin service account (dev bypass aside) --
    # KeycloakPrincipalDirectory.resolve is patched below (test-only) rather
    # than hit a real Keycloak, so these fake credentials are only here to
    # satisfy that startup check.
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_ID", "test-admin-client")
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_SECRET", "test-admin-secret")
    monkeypatch.setattr(
        "af_mcp_broker.principal_directory.KeycloakPrincipalDirectory.resolve",
        _fake_directory_resolve,
    )
    _TEST_PRINCIPAL_GROUPS.clear()
    get_settings.cache_clear()
    prime_jwks([sig_key.jwk])

    return app


@pytest.fixture
def running_broker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    toy_backend_url: str,
    selfpfx_backend_url: str,
    dead_backend_url: str,
    sig_key: Any,
    prime_jwks: Any,
):
    """Boot the real af_mcp_broker.app.app (module-level singleton, same
    object every test module shares) served in-process, wired to
    three test backends via a temp services.yaml/policy.yaml."""
    return _boot_broker(
        monkeypatch,
        tmp_path,
        _services_yaml(toy_backend_url, selfpfx_backend_url, dead_backend_url),
        sig_key,
        prime_jwks,
    )


# The reasons running_broker_with_excluded_tools gives its exclusions.
_TOY_EXCLUDE_REASON = "Infrastructure only: jobs advertise themselves."
_SELFPFX_EXCLUDE_REASON = "Infrastructure only: use selfpfx_ping."


@pytest.fixture
def running_broker_with_excluded_tools(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    toy_backend_url: str,
    selfpfx_backend_url: str,
    dead_backend_url: str,
    sig_key: Any,
    prime_jwks: Any,
):
    """Same wiring as running_broker, but toy's (namespaced) and selfpfx's
    (un-namespaced, apply_namespace: false) entries each exclude one native
    tool name (issue #173) -- exercises exclude_tools under both namespace
    conventions in one broker instance."""
    return _boot_broker(
        monkeypatch,
        tmp_path,
        _services_yaml(
            toy_backend_url,
            selfpfx_backend_url,
            dead_backend_url,
            toy_exclude_tools={"advertise_to_collector": _TOY_EXCLUDE_REASON},
            selfpfx_exclude_tools={
                "selfpfx_advertise_to_collector": _SELFPFX_EXCLUDE_REASON
            },
        ),
        sig_key,
        prime_jwks,
    )


def _bearer_client(server: ASGIServer, token: str) -> Client:
    return server.client(headers={"Authorization": f"Bearer {token}"})


async def _list_tool_names(server: ASGIServer, token: str) -> set[str]:
    async with _bearer_client(server, token) as client:
        tools = await client.list_tools()
    return {t.name for t in tools}


async def test_entitled_principal_sees_namespaced_and_selfprefixed_tools(
    running_broker, sig_key
):
    token = sig_key.sign(make_claims())
    _TEST_PRINCIPAL_GROUPS["user-123"] = ["atlas"]

    async with run_broker_in_process(running_broker) as server:
        names = await _list_tool_names(server, token)

    # toy's tools are namespaced ("toy_echo"); selfpfx's are not
    # (apply_namespace=false) -- and the never-served "dead" backend
    # contributes nothing, but does not prevent the others from listing
    # (provider_error_strategy defaults to "warn").
    assert "toy_echo" in names
    assert "toy_seen_headers" in names
    assert "selfpfx_ping" in names
    assert not any(n.startswith("dead_") for n in names)


async def test_unentitled_principal_does_not_see_gated_tools(running_broker, sig_key):
    token = sig_key.sign(make_claims())
    _TEST_PRINCIPAL_GROUPS["user-123"] = []

    async with run_broker_in_process(running_broker) as server:
        names = await _list_tool_names(server, token)

    # No read_data permission -> toy's tools (required_permission=read_data)
    # are filtered out, but the open selfpfx tool is still visible.
    assert "toy_echo" not in names
    assert "toy_seen_headers" not in names
    assert "selfpfx_ping" in names


async def test_missing_bearer_rejected(running_broker):
    """A missing bearer must produce a genuine HTTP 401 (issue #138/#144
    step 1), not an HTTP 200 carrying a JSON-RPC -32602 error --
    MCP client OAuth discovery is gated on the real status code, and a
    generic JSON-RPC error gave users no actionable signal for an expired
    token either.

    Verified directly over the wire with a bare httpx2 request rather than
    through ``fastmcp.Client``: mcp SDK v2's streamable-HTTP client (used by
    ``fastmcp.Client``) normalizes *any* non-2xx, non-404 HTTP response
    without a JSON-RPC-shaped body into a generic
    ``MCPError(INTERNAL_ERROR, "Server returned an error response")`` --
    the real status code and headers are not recoverable from that
    exception at all, so asserting through the client would not
    prove what this test exists to prove.
    """
    async with (
        run_broker_in_process(running_broker) as server,
        server.http_client() as http_client,
    ):
        resp = await http_client.post(
            server.url,
            headers={"Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
                "params": {},
            },
        )

    assert resp.status_code == 401
    assert resp.headers.get("www-authenticate") == "Bearer"


async def test_tool_call_round_trips_to_backend(running_broker, sig_key):
    token = sig_key.sign(make_claims())
    _TEST_PRINCIPAL_GROUPS["user-123"] = ["atlas"]

    async with (
        run_broker_in_process(running_broker) as server,
        _bearer_client(server, token) as client,
    ):
        result = await client.call_tool("toy_echo", {"message": "hello"})

    assert result.data == "hello"


async def test_authorization_header_not_forwarded_to_backend(running_broker, sig_key):
    """The core security property of PR A's client_factory: the caller's
    inbound Authorization header must never reach a backend."""
    token = sig_key.sign(make_claims())
    _TEST_PRINCIPAL_GROUPS["user-123"] = ["atlas"]

    async with (
        run_broker_in_process(running_broker) as server,
        _bearer_client(server, token) as client,
    ):
        result = await client.call_tool("toy_seen_headers", {})

    assert "authorization" not in result.data


async def test_two_tools_calls_list_each_backend_once_not_per_call(
    running_broker, sig_key, monkeypatch: pytest.MonkeyPatch
):
    """issue #320: a ``tools/call`` resolves its tool by name, which lists the
    owning backend through ``_ObservableProxyProvider``'s per-(subject,
    service) cache (fastmcp's ``ProxyProvider._get_tool`` falls back to
    ``_list_tools``). Prove two ``tools/call`` requests from the same user
    list each backend once total, not once per call -- counted by wrapping the
    base ``ProxyProvider._list_tools`` (below the cache) rather than trusting a
    fake backend's own request log. The modern protocol
    (``mode="2026-07-28"``) is forced so the SEP-2243 validation path is also
    present; with fastmcp >=4.2 it adds no listing of its own (see
    ``test_argument_bearing_call_burst_does_not_fan_out_to_every_backend``).
    """
    token = sig_key.sign(make_claims())
    _TEST_PRINCIPAL_GROUPS["user-123"] = ["atlas"]

    call_counts: dict[str, int] = {}
    original_list_tools = ProxyProvider._list_tools

    async def _counting_list_tools(self: Any) -> Any:
        call_counts[self._service_name] = call_counts.get(self._service_name, 0) + 1
        return await original_list_tools(self)

    monkeypatch.setattr(ProxyProvider, "_list_tools", _counting_list_tools)

    async with (
        run_broker_in_process(running_broker) as server,
        server.client(
            headers={"Authorization": f"Bearer {token}"}, mode="2026-07-28"
        ) as client,
    ):
        assert client.protocol_version == "2026-07-28"
        await client.call_tool("toy_echo", {"message": "hello"})
        await client.call_tool("toy_echo", {"message": "world"})

    # At least one backend must have been listed at all (a vacuously empty
    # call_counts would mean the tool lookup never listed) -- and every
    # backend that was, was listed exactly once across both calls.
    assert call_counts
    assert all(count == 1 for count in call_counts.values())


async def test_second_session_same_user_lists_every_kind_from_cache(
    running_broker, sig_key, monkeypatch: pytest.MonkeyPatch
):
    """issue #320 follow-up: ``resources/list``, ``resources/templates/list``,
    and ``prompts/list`` fan out to every backend uncached exactly like
    ``tools/list`` does without the per-(subject, service) cache -- fastmcp's
    ``ProxyProvider._list_resources``/``_list_resource_templates``/
    ``_list_prompts`` (``server/providers/proxy.py``) never consult their own
    freshness cache (only the per-lookup ``_get_resource``/etc. do), same as
    ``_list_tools`` unwrapped by ``_ObservableProxyProvider``.

    Confirmed by measuring base ``ProxyProvider._list_*`` call counts across
    two client sessions for the same subject without this cache: a
    fresh session's connect alone triggers no listing at all, one full round
    of all four listings hits every backend exactly once per kind, and a
    second session's round leaves ``_list_tools`` at 1 (already cached by
    issue #320) while ``_list_resources``/``_list_resource_templates``/
    ``_list_prompts`` each climb to 2 -- re-fanning-out on every reconnect.
    This test asserts that, with the cache, a second session's full round
    adds zero further base calls for any of the four kinds.
    """
    token = sig_key.sign(make_claims())
    _TEST_PRINCIPAL_GROUPS["user-123"] = ["atlas"]

    counts: dict[str, int] = {}

    def _wrap(name: str) -> Any:
        original = getattr(ProxyProvider, name)

        async def _counting(self: Any, *a: Any, **kw: Any) -> Any:
            key = f"{self._service_name}.{name}"
            counts[key] = counts.get(key, 0) + 1
            return await original(self, *a, **kw)

        return _counting

    for name in (
        "_list_tools",
        "_list_resources",
        "_list_resource_templates",
        "_list_prompts",
    ):
        monkeypatch.setattr(ProxyProvider, name, _wrap(name))

    async def _list_everything(client: Client) -> None:
        await client.list_tools()
        await client.list_resources()
        await client.list_resource_templates()
        await client.list_prompts()

    async with run_broker_in_process(running_broker) as server:
        async with _bearer_client(server, token) as client:
            await _list_everything(client)

        counts_after_first_session = dict(counts)

        async with _bearer_client(server, token) as client:
            await _list_everything(client)

    # Every backend was listed exactly once per kind on the first (cold) round.
    assert counts_after_first_session
    assert all(count == 1 for count in counts_after_first_session.values())
    # The second session for the same subject must be served entirely from
    # cache -- no key's count may have grown past the first round.
    assert counts == counts_after_first_session


# ---------------------------------------------------------------------------
# exclude_tools end to end (issue #173): a service's excluded native tool
# name must be invisible to tools/list AND refused on tools/call exactly
# like a name the backend never advertised -- for both a namespaced service
# (toy) and an apply_namespace: false one (selfpfx).
# ---------------------------------------------------------------------------


async def test_exclude_tools_omits_the_tool_from_tools_list(
    running_broker_with_excluded_tools, sig_key
):
    token = sig_key.sign(make_claims())
    _TEST_PRINCIPAL_GROUPS["user-123"] = ["atlas"]

    async with run_broker_in_process(running_broker_with_excluded_tools) as server:
        names = await _list_tool_names(server, token)

    # Excluded from both the namespaced (toy) and un-namespaced (selfpfx)
    # service's listing ...
    assert "toy_advertise_to_collector" not in names
    assert "selfpfx_advertise_to_collector" not in names
    # ... while each service's other tool is unaffected.
    assert "toy_echo" in names
    assert "selfpfx_ping" in names


@pytest.mark.parametrize(
    ("tool_name", "reason"),
    [
        pytest.param(
            "toy_advertise_to_collector", _TOY_EXCLUDE_REASON, id="namespaced"
        ),
        pytest.param(
            "selfpfx_advertise_to_collector",
            _SELFPFX_EXCLUDE_REASON,
            id="apply_namespace_false",
        ),
    ],
)
async def test_call_of_excluded_tool_is_a_tool_error_carrying_the_reason(
    running_broker_with_excluded_tools, sig_key, tool_name: str, reason: str
):
    """issue #575: an entitled caller who calls an excluded name is told it is
    turned off and why -- an isError result, not "unknown tool" -- and the
    backend tool never runs."""
    token = sig_key.sign(make_claims())
    _TEST_PRINCIPAL_GROUPS["user-123"] = ["atlas"]

    async with (
        run_broker_in_process(running_broker_with_excluded_tools) as server,
        _bearer_client(server, token) as client,
    ):
        result = await client.call_tool(tool_name, {}, raise_on_error=False)

    assert result.is_error
    text = result.content[0].text
    assert f"'{tool_name}' is excluded on this gateway" in text
    assert reason in text
    assert "Unknown tool" not in text
    assert "advertised" not in text


async def test_unentitled_call_of_excluded_tool_gets_the_same_denial_as_today(
    running_broker_with_excluded_tools, sig_key
):
    """issue #575: a caller not entitled to the service learns nothing from an
    exclusion -- the excluded name is denied exactly like any other name of
    the service, and the reason never appears."""
    token = sig_key.sign(make_claims())
    _TEST_PRINCIPAL_GROUPS["user-123"] = []

    async with (
        run_broker_in_process(running_broker_with_excluded_tools) as server,
        _bearer_client(server, token) as client,
    ):
        with pytest.raises(ToolError) as excluded_exc_info:
            await client.call_tool("toy_advertise_to_collector", {})
        with pytest.raises(ToolError) as unknown_exc_info:
            await client.call_tool("toy_this_tool_was_never_advertised", {})

    def _without_audit_id(exc: ToolError) -> str:
        return str(exc).split("(audit_id")[0]

    assert type(excluded_exc_info.value) is type(unknown_exc_info.value)
    assert _without_audit_id(excluded_exc_info.value) == _without_audit_id(
        unknown_exc_info.value
    )
    assert "Authorization denied" in str(excluded_exc_info.value)
    assert _TOY_EXCLUDE_REASON not in str(excluded_exc_info.value)


async def test_argument_bearing_call_burst_does_not_fan_out_to_every_backend(
    running_broker, sig_key, monkeypatch: pytest.MonkeyPatch
):
    """issue #333: a burst of argument-bearing ``tools/call`` requests on the
    modern protocol must not list every backend per call. The mcp SDK (>=2.3)
    validates ``Mcp-Param-*`` headers through its opt-in
    ``get_tool_input_schema`` hook, which fastmcp (>=4.2) serves from a
    wire-schema cache; without the hook the SDK runs the aggregator's full
    ``tools/list`` before each such call.

    Counted on ``AggregateProvider._list_tools``, the fan-out over every
    backend, which a single-tool lookup never reaches -- so the count does not
    depend on the per-(subject, service) cache below it. The client's own
    post-call output-schema validation (``validate_tool_result``) re-lists
    tools when the called tool declares no output schema; it is stubbed out so
    the only ``tools/list`` requests the server sees are the SDK's validation
    path."""
    token = sig_key.sign(make_claims())
    _TEST_PRINCIPAL_GROUPS["user-123"] = ["atlas"]

    async def _skip_output_validation(self: Any, name: str, result: Any) -> None:
        return None

    monkeypatch.setattr(ClientSession, "validate_tool_result", _skip_output_validation)

    fan_outs = 0
    original_list_tools = AggregateProvider._list_tools

    async def _counting_list_tools(self: Any) -> Any:
        nonlocal fan_outs
        fan_outs += 1
        return await original_list_tools(self)

    monkeypatch.setattr(AggregateProvider, "_list_tools", _counting_list_tools)

    burst_size = 8
    async with (
        run_broker_in_process(running_broker) as server,
        server.client(
            headers={"Authorization": f"Bearer {token}"}, mode="2026-07-28"
        ) as client,
    ):
        assert client.protocol_version == "2026-07-28"
        # The first call may list once while the wire-schema cache is cold;
        # what must not happen is a further listing per call after that.
        await client.call_tool("toy_echo", {"message": "first"})
        after_first_call = fan_outs
        for i in range(burst_size):
            await client.call_tool("toy_echo", {"message": f"call-{i}"})

    assert fan_outs == after_first_call
