from __future__ import annotations

# GET /v1/catalog/{backend}/tools -- the portal's per-backend tool listing.
# The endpoint reuses the aggregator's list-time credential logic
# (aggregator.resolve_list_time_credential / fetch_service_tool_listing, the
# issue #121 best-effort mint), so these tests mirror
# test_mcp_list_time_credentials.py's backend zoo: an open backend, an
# auth-gated backend that 401s any request without a recognized minted
# bearer (rucio-mcp's shape), and a dead URL. Real HTTP backends throughout,
# no transport mocks -- only the FastAPI route itself is driven in-process
# via httpx2's ASGITransport.
import asyncio
import json
import re
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
import structlog
import structlog.testing
from broker_state_helpers import make_broker_state, set_broker_state
from conftest import (
    HungBackend,
    run_inprocess_asgi_app,
    run_inprocess_server,
)
from fastapi import FastAPI
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import Middleware as FastMCPMiddleware
from fastmcp.utilities.http import find_available_port
from mcp.types import ToolAnnotations
from starlette.middleware import Middleware
from starlette.responses import JSONResponse

from af_mcp_broker import service_tools
from af_mcp_broker.api import catalog_tools
from af_mcp_broker.api.auth import keycloak_dependency
from af_mcp_broker.authorization import EntitlementPolicy
from af_mcp_broker.config import Settings
from af_mcp_broker.constants import BUILTIN_SERVICE_NAME
from af_mcp_broker.credentials import (
    CredentialKind,
    CredentialProvider,
    CredentialRegistry,
    ExecutionModel,
    IssuedCredential,
)
from af_mcp_broker.mcp.diagnostics import register_diagnostic_tools
from af_mcp_broker.service_registry import (
    DIAGNOSTIC_TOOL_NAMES,
    ServiceRegistry,
    ServiceSpec,
)
from af_mcp_broker.shared_state import InMemorySharedState
from af_mcp_broker.usage.store import InMemoryUsageStore

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from af_mcp_broker.principal import Principal

_TOKEN_RE = re.compile(r"Bearer token-for-(\w+)")


def _auth_gated_backend() -> Any:
    """Mirrors rucio-mcp (and test_mcp_list_time_credentials.py's "secure"
    backend): an ASGI middleware 401s any request lacking a recognizable
    minted bearer before JSON-RPC dispatch, so even tools/list needs a
    credential."""
    mcp = FastMCP(name="auth-gated-backend")

    @mcp.tool
    def whoami() -> str | None:
        """Echo the Authorization header this backend received."""
        return get_http_headers(include={"authorization"}).get("authorization")

    class _RequireMintedBearer:
        def __init__(self, app: Any) -> None:
            self.app = app

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] == "http":
                headers = dict(scope["headers"])
                auth = headers.get(b"authorization", b"").decode()
                if not _TOKEN_RE.fullmatch(auth):
                    response = JSONResponse({"error": "unauthorized"}, status_code=401)
                    await response(scope, receive, send)
                    return
            await self.app(scope, receive, send)

    return mcp.http_app(path="/mcp", middleware=[Middleware(_RequireMintedBearer)])


def _open_backend() -> FastMCP:
    mcp = FastMCP(name="open-backend")

    @mcp.tool
    def ping() -> str:
        """Answer with pong."""
        return "pong"

    @mcp.tool
    def submit(payload: str) -> str:
        """Pretend to submit something."""
        return payload

    return mcp


def _annotated_backend() -> FastMCP:
    """A backend declaring the annotations/outputSchema metadata issue #238
    B.7 forwards through GET /v1/catalog/{service}/tools."""
    mcp = FastMCP(name="annotated-backend")

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
    def read_thing() -> str:
        """Read something, declaring an outputSchema and read_only_hint."""
        return "value"

    @mcp.tool
    def bare_thing():  # deliberately untyped: no return annotation, no outputSchema
        """No annotations, no return type annotation, so no outputSchema."""
        return "untyped"

    return mcp


@pytest.fixture
async def open_backend_url() -> AsyncIterator[str]:
    async with run_inprocess_server(_open_backend(), path="/mcp") as url:
        yield url


@pytest.fixture
async def annotated_backend_url() -> AsyncIterator[str]:
    async with run_inprocess_server(_annotated_backend(), path="/mcp") as url:
        yield url


def _condor_like_backend() -> FastMCP:
    """Two tools mirroring the dict-form required_permission worked example
    (query_jobs read-only/read_monitoring, submit_job state-changing/
    manage_jobs by default)."""
    mcp = FastMCP(name="condor-like-backend")

    @mcp.tool
    def query_jobs() -> str:
        """List queued jobs."""
        return "[]"

    @mcp.tool
    def submit_job(payload: str) -> str:
        """Submit a job."""
        return payload

    return mcp


@pytest.fixture
async def condor_like_backend_url() -> AsyncIterator[str]:
    async with run_inprocess_server(_condor_like_backend(), path="/mcp") as url:
        yield url


@pytest.fixture
async def secure_backend_url() -> AsyncIterator[str]:
    async with run_inprocess_asgi_app(_auth_gated_backend()) as url:
        yield f"{url}/mcp"


@pytest.fixture
def dead_backend_url() -> str:
    port = find_available_port()
    return f"http://127.0.0.1:{port}/mcp"


class _RecordingBackend:
    """ASGI middleware recording every request the backend receives."""

    def __init__(self, app: Any, requests: list[str]) -> None:
        self.app = app
        self.requests = requests

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            self.requests.append(scope["path"])
        await self.app(scope, receive, send)


class _FailingIssuer:
    """A broker token issuer that fails the test if asked to mint anything."""

    def mint(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no identity token may be minted for an unlinked caller")


class _FakeProvider(CredentialProvider):
    """Mints "token-for-<unixname>" (recognized by _auth_gated_backend's
    middleware) -- or a configurable garbage token to exercise the
    "unauthorized" classification (an injected credential the backend itself
    rejects)."""

    cred_class = "fake"
    execution_model = ExecutionModel.DELEGATED

    def __init__(
        self,
        *,
        unlinked_subjects: frozenset[str] = frozenset(),
        rejected_subjects: frozenset[str] = frozenset(),
        expired_subjects: frozenset[str] = frozenset(),
        mint_garbage: bool = False,
    ) -> None:
        self.unlinked_subjects = unlinked_subjects
        self.rejected_subjects = rejected_subjects
        self.expired_subjects = expired_subjects
        self.mint_garbage = mint_garbage

    async def is_linked(self, principal: Principal) -> bool:
        return (
            principal.subject not in self.unlinked_subjects
            and principal.subject not in self.rejected_subjects
            and principal.subject not in self.expired_subjects
        )

    async def is_rejected(self, principal: Principal) -> bool:
        return principal.subject in self.rejected_subjects

    async def is_expired(self, principal: Principal) -> bool:
        return principal.subject in self.expired_subjects

    async def issue(
        self,
        principal: Principal,
        target: str,
        min_remaining_seconds: int = 300,
        passphrase: Any = None,
    ) -> IssuedCredential:
        token = "bogus!" if self.mint_garbage else f"token-for-{principal.unixname}"
        return IssuedCredential(
            cred_class=self.cred_class,
            target=target,
            kind=CredentialKind.BEARER,
            expires_at=time.time() + 3600,
            payload={"access_token": token},
            audit_id="test-audit",
            source="test",
            execution_model=self.execution_model,
        )


@pytest.fixture
def policy() -> EntitlementPolicy:
    return EntitlementPolicy(
        group_permissions={"atlas": ["read_data"], "__authenticated__": []},
    )


def _spec(name: str, url: str, **overrides: Any) -> ServiceSpec:
    defaults: dict[str, Any] = {
        "prefix": name,
        "transport": "http",
        "required_permission": "__none__",
        "auth_type": "none",
        "description": f"The {name} backend.",
        "display_name": name.title(),
    }
    defaults.update(overrides)
    return ServiceSpec(name=name, url=url, **defaults)


def _make_app(
    registry: ServiceRegistry,
    policy: EntitlementPolicy,
    credential_registry: CredentialRegistry | None = None,
    principal_state: dict[str, Any] | None = None,
    broker_token_issuer: Any = None,
) -> tuple[FastAPI, dict[str, Any]]:
    """Minimal FastAPI app carrying only the catalog-tools router plus the BrokerState
    the route reads. Returns the
    app and the mutable ``{"principal": ...}`` holder (swap the value to
    change who the caller is, same trick as conftest's app_client)."""
    state = principal_state if principal_state is not None else {}
    app = FastAPI()
    app.include_router(catalog_tools.router, prefix="/v1")
    app.state.broker = make_broker_state(
        service_registry=registry,
        entitlement_policy=policy,
        credential_registry=credential_registry or CredentialRegistry(),
        broker_token_issuer=broker_token_issuer,
    )
    app.dependency_overrides[keycloak_dependency] = lambda: state["principal"]
    return app, state


@asynccontextmanager
async def _api_client(app: FastAPI) -> AsyncIterator[httpx2.AsyncClient]:
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _get_tools(app: FastAPI, backend: str) -> httpx2.Response:
    async with _api_client(app) as client:
        return await client.get(f"/v1/catalog/{backend}/tools")


# ---------------------------------------------------------------------------
# Shape and 404
# ---------------------------------------------------------------------------


async def test_unknown_backend_is_404(
    policy: EntitlementPolicy, make_principal: Callable[..., Any]
) -> None:
    app, state = _make_app(ServiceRegistry(), policy)
    state["principal"] = make_principal(groups=["atlas"])
    resp = await _get_tools(app, "no-such-backend")
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "service 'no-such-backend' is not registered"


async def test_open_backend_lists_namespaced_tools(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    open_backend_url: str,
) -> None:
    registry = ServiceRegistry()
    registry.register(_spec("open", open_backend_url))
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "open")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["name"] == "open"
    assert body["display_name"] == "Open"
    assert body["description"] == "The open backend."
    assert body["status"] == "ok"
    assert body["status_detail"]
    tools = {t["name"]: t for t in body["tools"]}
    # apply_namespace=True (the default): names are what /mcp callers see.
    assert "open_ping" in tools
    assert tools["open_ping"]["description"]
    assert tools["open_ping"]["action_type"] == "read"
    # A scalar/omitted-permission service reports "__none__" per-tool too --
    # the same "no gate at all" convention GET /v1/catalog uses.
    assert tools["open_ping"]["permission"] == "__none__"
    # Light payload by design: never a tool's full input schema.
    assert "inputSchema" not in resp.text
    assert "input_schema" not in resp.text


async def test_tool_listing_carries_annotations_and_output_schema_presence(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    annotated_backend_url: str,
) -> None:
    """issue #238 B.7: GET /v1/catalog/{service}/tools must carry the same
    annotations/outputSchema-presence metadata a real tools/list through
    /mcp does, not just name/description/permission -- otherwise the portal
    can never show a read/write badge even once a backend declares one."""
    registry = ServiceRegistry()
    registry.register(_spec("annotated", annotated_backend_url))
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "annotated")
    assert resp.status_code == 200, resp.text
    tools = {t["name"]: t for t in resp.json()["tools"]}

    # ToolAnnotations serializes over the wire the same way MCP's own JSON-RPC
    # wire format does -- camelCase -- even though the SDK's Python-side
    # field names are snake_case (see mcp/diagnostics.py's ToolAnnotations
    # construction); FastAPI's response_model_by_alias default matches that.
    read_thing = tools["annotated_read_thing"]
    assert read_thing["annotations"]["readOnlyHint"] is True
    assert read_thing["annotations"]["openWorldHint"] is True
    assert read_thing["has_output_schema"] is True

    bare_thing = tools["annotated_bare_thing"]
    assert bare_thing["annotations"] is None
    assert bare_thing["has_output_schema"] is False


async def test_display_name_falls_back_to_service_name(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    open_backend_url: str,
) -> None:
    registry = ServiceRegistry()
    registry.register(_spec("open", open_backend_url, display_name=""))
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "open")
    assert resp.status_code == 200, resp.text
    assert resp.json()["display_name"] == "open"


async def test_apply_namespace_false_keeps_raw_tool_names(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    open_backend_url: str,
) -> None:
    """A self-prefixing backend (rucio-mcp's shape) opts out of aggregator
    namespacing -- the listing must show its raw names, same as /mcp does."""
    registry = ServiceRegistry()
    registry.register(_spec("open", open_backend_url, apply_namespace=False))
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "open")
    assert resp.status_code == 200, resp.text
    names = {t["name"] for t in resp.json()["tools"]}
    assert "ping" in names
    assert "open_ping" not in names


async def test_exclude_tools_omits_the_configured_tool(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    open_backend_url: str,
) -> None:
    """issue #173: a service's exclude_tools entry must be invisible here too
    -- fetch_service_tool_listing feeds this endpoint the same native-name
    filtering _ObservableProxyProvider applies for a real tools/list through
    /mcp, so the portal's catalog can never show a tool /mcp itself hides."""
    registry = ServiceRegistry()
    registry.register(
        _spec("open", open_backend_url, exclude_tools={"submit": "Use ping."})
    )
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "open")
    assert resp.status_code == 200, resp.text
    names = {t["name"] for t in resp.json()["tools"]}
    assert "open_ping" in names
    assert "open_submit" not in names


async def test_excluded_tools_are_listed_with_their_reasons(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    open_backend_url: str,
) -> None:
    """issue #575: the portal says which tools are turned off and why, by wire name."""
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "open",
            open_backend_url,
            exclude_tools={"submit": "Submits to the shared pool; use ping."},
        )
    )
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "open")
    assert resp.status_code == 200, resp.text
    assert resp.json()["excluded_tools"] == [
        {"name": "open_submit", "reason": "Submits to the shared pool; use ping."}
    ]


async def test_excluded_tools_are_hidden_from_a_caller_without_access(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    open_backend_url: str,
) -> None:
    """issue #575: a caller who holds none of the service's permissions learns no tool name from its exclusions."""
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "gated",
            open_backend_url,
            required_permission="read_data",
            exclude_tools={"submit": "Use ping."},
        )
    )
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "gated")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "permission_required"
    assert resp.json()["excluded_tools"] == []


async def test_action_type_reflects_policy_tool_overrides(
    make_principal: Callable[..., Any],
    open_backend_url: str,
) -> None:
    """Per-tool action_type resolves through the same get_action_type glob
    overrides real enforcement uses -- keyed by the namespaced name, exactly
    as AuthorizationMiddleware sees an invocation."""
    policy = EntitlementPolicy(
        group_permissions={"__authenticated__": []},
        target_action_types={"open": {"open_submit": "state_change"}},
    )
    registry = ServiceRegistry()
    registry.register(_spec("open", open_backend_url))
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "open")
    assert resp.status_code == 200, resp.text
    tools = {t["name"]: t["action_type"] for t in resp.json()["tools"]}
    assert tools["open_submit"] == "state_change"
    assert tools["open_ping"] == "read"


# ---------------------------------------------------------------------------
# Per-caller statuses -- a backend never vanishes; status says why instead.
# ---------------------------------------------------------------------------


async def test_permission_required_without_contacting_backend(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    dead_backend_url: str,
) -> None:
    """A caller lacking the required permission gets "permission_required"
    -- derived locally, before any connection attempt (the dead URL proves
    no probe happened: it would classify "unavailable" instead)."""
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "secure",
            dead_backend_url,
            required_permission="read_data",
            auth_type="bearer",
        )
    )
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "secure")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "permission_required"
    assert body["status_detail"]
    assert body["tools"] == []


@pytest.mark.parametrize(
    ("support", "contact"),
    [
        pytest.param({}, "your facility's administrators", id="unset"),
        pytest.param(
            {
                "support_name": "AF support",
                "support_url": "https://support.example.org",
            },
            "AF support (https://support.example.org)",
            id="set",
        ),
    ],
)
async def test_permission_required_detail_names_the_support_contact(
    support: dict[str, str],
    contact: str,
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    dead_backend_url: str,
) -> None:
    """The "Contact ..." sentence names the configured support contact (issue #556)."""
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "secure",
            dead_backend_url,
            required_permission="read_data",
            auth_type="bearer",
        )
    )
    app, state = _make_app(registry, policy)
    set_broker_state(app, settings=Settings(**support))
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "secure")

    assert resp.status_code == 200, resp.text
    assert resp.json()["status_detail"] == (
        "Your account doesn't have the access this service requires. "
        f"Contact {contact}."
    )


async def test_not_linked_status_for_unlinked_caller(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    secure_backend_url: str,
) -> None:
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "secure",
            secure_backend_url,
            required_permission="read_data",
            auth_type="bearer",
        )
    )
    credential_registry = CredentialRegistry()
    credential_registry.register(
        "secure", _FakeProvider(unlinked_subjects=frozenset({"sub-abc"}))
    )
    app, state = _make_app(registry, policy, credential_registry)
    state["principal"] = make_principal(groups=["atlas"])

    resp = await _get_tools(app, "secure")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "not_linked"
    assert body["tools"] == []


@pytest.mark.parametrize("auth_type", ["bearer", "x509", "krb5", "servicex"])
async def test_not_linked_caller_never_reaches_the_backend(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    auth_type: str,
) -> None:
    """For every credentialed auth_type a caller must have the credential
    linked for tools to be listed: the /v1 listing reports "not_linked"
    without minting a token or contacting the backend (same outcome as a
    tools/list through /mcp)."""
    requests: list[str] = []
    backend_app = _RecordingBackend(_open_backend().http_app(path="/mcp"), requests)
    async with run_inprocess_asgi_app(backend_app) as backend_url:
        registry = ServiceRegistry()
        registry.register(
            _spec(
                "redeemer",
                f"{backend_url}/mcp",
                required_permission="read_data",
                auth_type=auth_type,
            )
        )
        credential_registry = CredentialRegistry()
        credential_registry.register(
            "redeemer", _FakeProvider(unlinked_subjects=frozenset({"sub-abc"}))
        )
        app, state = _make_app(
            registry,
            policy,
            credential_registry,
            broker_token_issuer=_FailingIssuer(),
        )
        state["principal"] = make_principal(groups=["atlas"])

        resp = await _get_tools(app, "redeemer")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "not_linked"
    assert body["tools"] == []
    assert requests == []


@pytest.mark.parametrize(
    ("stored", "expected_status", "expected_detail"),
    [
        (
            "rejected_subjects",
            "unauthorized",
            "Your linked credential was rejected. Re-link your identity.",
        ),
        (
            "expired_subjects",
            "expired",
            "Your linked credential expired. Re-link your identity.",
        ),
    ],
    ids=["rejected", "expired"],
)
async def test_relink_bearer_caller_never_reaches_the_backend(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    stored: str,
    expected_status: str,
    expected_detail: str,
) -> None:
    """A rejected or expired credential is not linked, so the backend is not
    contacted; the status says which it was, matching the catalog's
    "rejected"/"expired" link state rather than "not_linked"."""
    requests: list[str] = []
    backend_app = _RecordingBackend(_open_backend().http_app(path="/mcp"), requests)
    async with run_inprocess_asgi_app(backend_app) as backend_url:
        registry = ServiceRegistry()
        registry.register(
            _spec(
                "secure",
                f"{backend_url}/mcp",
                required_permission="read_data",
                auth_type="bearer",
            )
        )
        credential_registry = CredentialRegistry()
        credential_registry.register(
            "secure", _FakeProvider(**{stored: frozenset({"sub-abc"})})
        )
        app, state = _make_app(registry, policy, credential_registry)
        state["principal"] = make_principal(groups=["atlas"])

        resp = await _get_tools(app, "secure")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == expected_status
    assert body["status_detail"] == expected_detail
    assert body["tools"] == []
    assert requests == []


async def test_linked_caller_lists_auth_gated_tools(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    secure_backend_url: str,
) -> None:
    """The core reuse property: the endpoint mints the caller's credential
    through the same provider path the aggregator's list-time branch uses,
    so an auth-gated backend (401 without a token, rucio-mcp's shape) still
    lists."""
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "secure",
            secure_backend_url,
            required_permission="read_data",
            auth_type="bearer",
        )
    )
    credential_registry = CredentialRegistry()
    credential_registry.register("secure", _FakeProvider())
    app, state = _make_app(registry, policy, credential_registry)
    state["principal"] = make_principal(groups=["atlas"])

    resp = await _get_tools(app, "secure")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok"
    assert "secure_whoami" in {t["name"] for t in body["tools"]}


async def test_unauthorized_when_injected_credential_is_rejected(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    secure_backend_url: str,
) -> None:
    """A minted-and-injected credential the backend 401s means the stored
    credential itself is bad -- "unauthorized" (re-link is the fix), never
    conflated with "not_linked" or a generic outage."""
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "secure",
            secure_backend_url,
            required_permission="read_data",
            auth_type="bearer",
        )
    )
    credential_registry = CredentialRegistry()
    credential_registry.register("secure", _FakeProvider(mint_garbage=True))
    app, state = _make_app(registry, policy, credential_registry)
    state["principal"] = make_principal(groups=["atlas"])

    resp = await _get_tools(app, "secure")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "unauthorized"


async def test_unlinked_caller_logs_skipped_at_info(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    secure_backend_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller who has not linked is an expected outcome: ``skipped`` at info, not a ``failed`` line."""
    monkeypatch.setattr(service_tools, "logger", structlog.get_logger("test"))
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "secure",
            secure_backend_url,
            required_permission="read_data",
            auth_type="bearer",
        )
    )
    credential_registry = CredentialRegistry()
    credential_registry.register(
        "secure", _FakeProvider(unlinked_subjects=frozenset({"sub-abc"}))
    )
    app, state = _make_app(registry, policy, credential_registry)
    state["principal"] = make_principal(groups=["atlas"])

    with structlog.testing.capture_logs() as logs:
        resp = await _get_tools(app, "secure")

    assert resp.status_code == 200, resp.text
    [entry] = [e for e in logs if e["event"].startswith("catalog.tools_list_")]
    assert entry["event"] == "catalog.tools_list_skipped"
    assert entry["log_level"] == "info"
    assert entry["status"] == "not_linked"
    assert entry["target"] == "secure"


async def test_unavailable_backend_logs_failed_at_warning(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    dead_backend_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backend that cannot be listed is a failure: ``failed`` at warning."""
    monkeypatch.setattr(service_tools, "logger", structlog.get_logger("test"))
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "dead",
            dead_backend_url,
            required_permission="read_data",
            auth_type="bearer",
        )
    )
    credential_registry = CredentialRegistry()
    credential_registry.register("dead", _FakeProvider())
    app, state = _make_app(registry, policy, credential_registry)
    state["principal"] = make_principal(groups=["atlas"])

    with structlog.testing.capture_logs() as logs:
        resp = await _get_tools(app, "dead")

    assert resp.status_code == 200, resp.text
    [entry] = [e for e in logs if e["event"].startswith("catalog.tools_list_")]
    assert entry["event"] == "catalog.tools_list_failed"
    assert entry["log_level"] == "warning"
    assert entry["status"] == "unavailable"


async def test_unavailable_when_backend_is_down(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    dead_backend_url: str,
) -> None:
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "dead",
            dead_backend_url,
            required_permission="read_data",
            auth_type="bearer",
        )
    )
    credential_registry = CredentialRegistry()
    credential_registry.register("dead", _FakeProvider())
    app, state = _make_app(registry, policy, credential_registry)
    state["principal"] = make_principal(groups=["atlas"])

    resp = await _get_tools(app, "dead")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "unavailable"
    assert body["tools"] == []


# One hung backend, or one hung credential lookup, must not hold the portal's
# per-service listing past the broker-wide listing deadline (issue #335): the
# same Settings.mcp_list_timeout_seconds that bounds /mcp's tools/list. The
# service's own timeout_seconds is set far above it so only the deadline can
# end the request early.
_LIST_DEADLINE_SECONDS = 0.5
_SERVICE_TIMEOUT_SECONDS = 20.0
_MAX_LIST_SECONDS = 8.0


def _with_list_deadline(app: FastAPI) -> None:
    set_broker_state(
        app, settings=Settings(mcp_list_timeout_seconds=_LIST_DEADLINE_SECONDS)
    )


async def test_timeout_when_backend_never_answers(
    policy: EntitlementPolicy, make_principal: Callable[..., Any]
) -> None:
    hung = HungBackend()
    async with run_inprocess_asgi_app(hung) as url:
        registry = ServiceRegistry()
        registry.register(
            _spec("hung", f"{url}/mcp", timeout_seconds=_SERVICE_TIMEOUT_SECONDS)
        )
        app, state = _make_app(registry, policy)
        _with_list_deadline(app)
        state["principal"] = make_principal(groups=[])

        started = time.monotonic()
        with structlog.testing.capture_logs() as logs:
            resp = await _get_tools(app, "hung")
        elapsed = time.monotonic() - started

    assert elapsed < _MAX_LIST_SECONDS
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "timeout"
    assert body["status_detail"] == (
        "This service did not respond in time. It may be slow or temporarily "
        "down, or it may have returned something unexpected — contact your "
        "facility's administrators if this persists."
    )
    assert body["tools"] == []
    [entry] = [e for e in logs if e["event"].startswith("catalog.tools_list_")]
    assert entry["event"] == "catalog.tools_list_failed"
    assert entry["log_level"] == "warning"
    assert entry["status"] == "timeout"
    assert entry["reason"] == "list_deadline_exceeded"


def _slow_listing_backend() -> FastMCP:
    """A backend that answers tools/list only after _SLOW_LISTING_SECONDS."""

    class _SlowToolsList(FastMCPMiddleware):
        async def on_list_tools(self, context: Any, call_next: Any) -> Any:
            await asyncio.sleep(_SLOW_LISTING_SECONDS)
            return await call_next(context)

    mcp = FastMCP(name="slow-backend", middleware=[_SlowToolsList()])

    @mcp.tool
    def ping() -> str:
        """Answer with pong."""
        return "pong"

    return mcp


# The service's own timeout_seconds ends the request before the listing
# deadline does, so the client-side timeout (classify_failure), not the
# deadline, decides the status.
_SHORT_SERVICE_TIMEOUT_SECONDS = 0.5
_SLOW_LISTING_SECONDS = 5.0


async def test_timeout_when_backend_answers_after_its_timeout_seconds(
    policy: EntitlementPolicy, make_principal: Callable[..., Any]
) -> None:
    async with run_inprocess_server(_slow_listing_backend(), path="/mcp") as url:
        registry = ServiceRegistry()
        registry.register(
            _spec("slow", url, timeout_seconds=_SHORT_SERVICE_TIMEOUT_SECONDS)
        )
        app, state = _make_app(registry, policy)
        state["principal"] = make_principal(groups=[])

        started = time.monotonic()
        with structlog.testing.capture_logs() as logs:
            resp = await _get_tools(app, "slow")
        elapsed = time.monotonic() - started

    assert elapsed < _SLOW_LISTING_SECONDS
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "timeout"
    assert body["tools"] == []
    [entry] = [e for e in logs if e["event"].startswith("catalog.tools_list_")]
    assert entry["event"] == "catalog.tools_list_failed"
    assert entry["log_level"] == "warning"
    assert entry["status"] == "timeout"


async def test_timeout_when_credential_lookup_never_answers(
    policy: EntitlementPolicy, make_principal: Callable[..., Any]
) -> None:
    class _HangingProvider(_FakeProvider):
        async def is_linked(self, principal: Principal) -> bool:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    registry = ServiceRegistry()
    registry.register(
        _spec(
            "stuck",
            "http://example.invalid/mcp",
            required_permission="read_data",
            auth_type="bearer",
            timeout_seconds=_SERVICE_TIMEOUT_SECONDS,
        )
    )
    credential_registry = CredentialRegistry()
    credential_registry.register("stuck", _HangingProvider())
    app, state = _make_app(registry, policy, credential_registry)
    _with_list_deadline(app)
    state["principal"] = make_principal(groups=["atlas"])

    started = time.monotonic()
    resp = await _get_tools(app, "stuck")
    elapsed = time.monotonic() - started

    assert elapsed < _MAX_LIST_SECONDS
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "timeout"
    assert body["tools"] == []


async def test_x509_backend_lists_with_broker_identity_token(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    secure_backend_url: str,
) -> None:
    """An x509 backend gets an AF Broker Identity Token at list time,
    mirroring the aggregator's _x509_factory list-time branch."""

    class _StubIssuer:
        def mint(
            self, subject: str, target: str, *, request_id: str | None = None
        ) -> tuple[str, float]:
            return f"token-for-{target}", time.time() + 300

    registry = ServiceRegistry()
    registry.register(
        _spec(
            "secure",
            secure_backend_url,
            required_permission="read_data",
            auth_type="x509",
        )
    )
    app, state = _make_app(registry, policy, broker_token_issuer=_StubIssuer())
    state["principal"] = make_principal(groups=["atlas"])

    resp = await _get_tools(app, "secure")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok"
    assert "secure_whoami" in {t["name"] for t in body["tools"]}


async def test_response_never_exposes_backend_url(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    open_backend_url: str,
) -> None:
    registry = ServiceRegistry()
    registry.register(_spec("open", open_backend_url))
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "open")
    assert resp.status_code == 200, resp.text
    assert "url" not in json.dumps(resp.json())


# ---------------------------------------------------------------------------
# Per-tool required_permission (dict form): different tools of the same
# service can require different permissions -- the listing must filter to
# just the ones the caller actually holds, not gate the whole service on one
# value, and each visible tool reports its own resolved permission.
# ---------------------------------------------------------------------------


async def test_dict_form_permission_filters_to_the_tools_caller_holds(
    make_principal: Callable[..., Any],
    condor_like_backend_url: str,
) -> None:
    policy = EntitlementPolicy(
        group_permissions={"__authenticated__": ["read_monitoring"]},
    )
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "condor_service",
            condor_like_backend_url,
            prefix="condor",
            required_permission={
                "__default__": "manage_jobs",
                "query_jobs": "read_monitoring",
            },
        )
    )
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "condor_service")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # Holding read_monitoring (but not manage_jobs) is still "some tool is
    # callable" -- not an all-or-nothing denial.
    assert body["status"] == "ok"
    tools = {t["name"]: t for t in body["tools"]}
    assert set(tools) == {"condor_query_jobs"}
    assert tools["condor_query_jobs"]["permission"] == "read_monitoring"


async def test_dict_form_permission_required_when_caller_holds_none_of_them(
    make_principal: Callable[..., Any],
    condor_like_backend_url: str,
) -> None:
    """Neither declared permission is held -- permission_required without
    ever contacting the backend (condor_like_backend_url would otherwise
    prove a probe happened by actually responding)."""
    policy = EntitlementPolicy(group_permissions={"__authenticated__": []})
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "condor_service",
            condor_like_backend_url,
            prefix="condor",
            required_permission={
                "__default__": "manage_jobs",
                "query_jobs": "read_monitoring",
            },
        )
    )
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "condor_service")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "permission_required"
    assert body["tools"] == []


async def test_dict_form_open_tool_listed_when_caller_holds_no_permission(
    make_principal: Callable[..., Any],
    condor_like_backend_url: str,
) -> None:
    """A "__none__" entry opens that tool to every caller, so a caller
    holding none of the map's real permissions still gets the service's
    open tool instead of permission_required."""
    policy = EntitlementPolicy(group_permissions={"__authenticated__": []})
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "condor_service",
            condor_like_backend_url,
            prefix="condor",
            required_permission={
                "__default__": "manage_jobs",
                "query_jobs": "__none__",
            },
        )
    )
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "condor_service")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok"
    assert {t["name"] for t in body["tools"]} == {"condor_query_jobs"}


async def test_dict_form_permission_holder_of_default_sees_default_tool(
    make_principal: Callable[..., Any],
    condor_like_backend_url: str,
) -> None:
    policy = EntitlementPolicy(
        group_permissions={"__authenticated__": ["manage_jobs"]},
    )
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "condor_service",
            condor_like_backend_url,
            prefix="condor",
            required_permission={
                "__default__": "manage_jobs",
                "query_jobs": "read_monitoring",
            },
        )
    )
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "condor_service")
    assert resp.status_code == 200, resp.text
    tools = {t["name"]: t for t in resp.json()["tools"]}
    assert set(tools) == {"condor_submit_job"}
    assert tools["condor_submit_job"]["permission"] == "manage_jobs"


async def test_dict_form_permission_without_default_hides_unlisted_tool(
    make_principal: Callable[..., Any],
    condor_like_backend_url: str,
) -> None:
    """No __default__: an unlisted tool is disabled for everyone, even a
    caller who holds every other permission this service can require."""
    policy = EntitlementPolicy(
        group_permissions={"__authenticated__": ["read_monitoring"]},
    )
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "condor_service",
            condor_like_backend_url,
            prefix="condor",
            required_permission={"query_jobs": "read_monitoring"},
        )
    )
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, "condor_service")
    assert resp.status_code == 200, resp.text
    tools = {t["name"] for t in resp.json()["tools"]}
    assert tools == {"condor_query_jobs"}


# ---------------------------------------------------------------------------
# TTL cache -- one process-wide catalog of tool schemas per backend, so
# repeated expands don't fan out to the backend every time. Statuses are
# never cached: entitlement/linkage run per caller on every request.
# ---------------------------------------------------------------------------


def _counting_backend() -> tuple[Any, dict[str, int]]:
    """The open backend wrapped in an ASGI middleware that counts every HTTP
    request it receives -- the cache tests' observable: a cache hit performs
    no backend traffic at all, a miss does (initialize + tools/list)."""
    counter = {"requests": 0}
    inner = _open_backend().http_app(path="/mcp")

    class _CountRequests:
        def __init__(self, app: Any) -> None:
            self.app = app

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] == "http":
                counter["requests"] += 1
            await self.app(scope, receive, send)

    return _CountRequests(inner), counter


async def test_successful_listing_is_served_from_cache(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
) -> None:
    """After one successful listing, a repeat request within the TTL is
    answered from cache -- no backend traffic at all on the second call."""
    registry = ServiceRegistry()
    credential_registry = CredentialRegistry()
    app, state = _make_app(registry, policy, credential_registry)
    state["principal"] = make_principal(groups=[])

    backend_app, counter = _counting_backend()
    async with run_inprocess_asgi_app(backend_app) as url:
        registry.register(_spec("open", f"{url}/mcp"))
        first = await _get_tools(app, "open")
        assert first.status_code == 200, first.text
        assert first.json()["status"] == "ok"
        requests_after_first = counter["requests"]
        assert requests_after_first > 0

        second = await _get_tools(app, "open")
        assert second.status_code == 200, second.text
        body = second.json()
        assert body["status"] == "ok"
        assert "open_ping" in {t["name"] for t in body["tools"]}
        assert counter["requests"] == requests_after_first


async def test_tools_cache_ttl_zero_disables_caching(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
) -> None:
    registry = ServiceRegistry()
    app, state = _make_app(registry, policy)
    state["principal"] = make_principal(groups=[])

    backend_app, counter = _counting_backend()
    async with run_inprocess_asgi_app(backend_app) as url:
        registry.register(_spec("open", f"{url}/mcp", tools_cache_ttl=0))
        first = await _get_tools(app, "open")
        assert first.json()["status"] == "ok"
        requests_after_first = counter["requests"]

        second = await _get_tools(app, "open")
        assert second.json()["status"] == "ok"
        assert counter["requests"] > requests_after_first


async def test_cache_never_masks_a_degraded_callers_status(
    policy: EntitlementPolicy,
    make_principal: Callable[..., Any],
    secure_backend_url: str,
) -> None:
    """A linked caller's successful listing populates the cache, but an
    unlinked caller must still see "not_linked" -- their credential state is
    evaluated live on every request, never papered over by another caller's
    cached success."""
    registry = ServiceRegistry()
    registry.register(
        _spec(
            "secure",
            secure_backend_url,
            required_permission="read_data",
            auth_type="bearer",
        )
    )
    credential_registry = CredentialRegistry()
    credential_registry.register(
        "secure", _FakeProvider(unlinked_subjects=frozenset({"sub-unlinked"}))
    )
    app, state = _make_app(registry, policy, credential_registry)

    state["principal"] = make_principal(groups=["atlas"], subject="sub-linked")
    first = await _get_tools(app, "secure")
    assert first.json()["status"] == "ok"

    state["principal"] = make_principal(groups=["atlas"], subject="sub-unlinked")
    second = await _get_tools(app, "secure")
    body = second.json()
    assert body["status"] == "not_linked"
    assert body["tools"] == []


# ---------------------------------------------------------------------------
# The builtin af-mcp service (issue #240): its methods are the aggregator's
# own local tools, so the endpoint lists them straight from the mounted
# FastMCP instance's local provider -- no backend HTTP fetch, no credential.
# ---------------------------------------------------------------------------


def _aggregator_with_diagnostic_tools(
    registry: ServiceRegistry, policy: EntitlementPolicy, settings: Any
) -> FastMCP:
    """A FastMCP instance carrying the real af_* methods, wired the same way
    build_aggregator() wires them (mcp/diagnostics.py's
    register_diagnostic_tools), so the listing below exercises the genuine
    tool names and descriptions rather than doubles."""
    mcp = FastMCP(name="test-aggregator")
    register_diagnostic_tools(
        mcp,
        registry,
        policy,
        CredentialRegistry(),
        {},
        {},
        {},
        settings,
        InMemorySharedState(),
        InMemoryUsageStore(),
    )
    return mcp


async def test_builtin_service_lists_the_af_methods_locally(
    policy: EntitlementPolicy, make_principal: Callable[..., Any], settings: Any
) -> None:
    """A zero-permission principal (the builtin's whole point: af_whoami/
    af_link_identity are the bootstrap methods) lists every af_* method with
    its real description -- served from the local provider, no network."""
    registry = ServiceRegistry()
    app, state = _make_app(registry, policy)
    set_broker_state(
        app,
        mcp_aggregator=_aggregator_with_diagnostic_tools(registry, policy, settings),
    )
    state["principal"] = make_principal(groups=[])

    resp = await _get_tools(app, BUILTIN_SERVICE_NAME)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["name"] == BUILTIN_SERVICE_NAME
    assert body["status"] == "ok"
    tools = {t["name"]: t for t in body["tools"]}
    assert set(tools) == set(DIAGNOSTIC_TOOL_NAMES)
    for tool in tools.values():
        assert tool["description"]
        assert tool["action_type"] == "read"
        # issue #238 B.6/B.7: every af_* tool declares read_only_hint=True,
        # and this local (non-network) listing path must carry it through
        # too, not just the remote fetch_service_tool_listing path.
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["has_output_schema"] is True
    # Light payload by design, same as every other service's listing.
    assert "inputSchema" not in resp.text
