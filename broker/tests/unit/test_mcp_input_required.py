from __future__ import annotations

from typing import TYPE_CHECKING, Any

import mcp_types
import pytest
from broker_state_helpers import authorization_middleware
from cryptography.fernet import Fernet
from fastmcp.tools.base import InputRequiredToolResult, ToolResult
from mcp.shared.exceptions import MCPError

from af_mcp_broker import metering as pipeline
from af_mcp_broker.authorization import EntitlementPolicy
from af_mcp_broker.mcp.input_required import (
    InputRequiredState,
    InvalidInputRequiredStateError,
)
from af_mcp_broker.mcp.middleware import authorization_mw
from af_mcp_broker.service_registry import ServiceRegistry, ServiceSpec

if TYPE_CHECKING:
    from af_mcp_broker.audit import AuditRecord


@pytest.fixture
def policy() -> EntitlementPolicy:
    return EntitlementPolicy(
        group_permissions={"atlas": ["read_data"], "__authenticated__": []},
    )


@pytest.fixture
def audits(monkeypatch: pytest.MonkeyPatch) -> list[AuditRecord]:
    """Capture every audit record the authorization middleware writes."""
    captured: list[AuditRecord] = []

    async def _capture(record: AuditRecord) -> None:
        captured.append(record)

    monkeypatch.setattr(authorization_mw, "write_audit", _capture)
    monkeypatch.setattr(pipeline, "write_audit", _capture)
    return captured


# ---------------------------------------------------------------------------
# The state codec itself: binding and expiry, without the transport's own
# sealing in front of it.
# ---------------------------------------------------------------------------


@pytest.fixture
def state() -> InputRequiredState:
    clock = {"now": 1_000_000.0}
    codec = InputRequiredState(
        Fernet(Fernet.generate_key()),
        issuer="https://broker.example",
        ttl_seconds=600,
        clock=lambda: clock["now"],
    )
    codec.clock_cell = clock  # type: ignore[attr-defined]
    return codec


def test_state_round_trips_for_the_bound_principal_tool_and_service(state) -> None:
    sealed = state.seal(subject="user-123", tool="toy_echo", service="toy")

    state.verify(sealed, subject="user-123", tool="toy_echo", service="toy")


@pytest.mark.parametrize(
    ("subject", "tool", "service"),
    [
        ("user-456", "toy_echo", "toy"),
        ("user-123", "toy_other", "toy"),
        ("user-123", "toy_echo", "rucio"),
    ],
    ids=["principal", "tool", "service"],
)
def test_state_bound_to_a_different_principal_tool_or_service_is_refused(
    state, subject, tool, service
) -> None:
    sealed = state.seal(subject="user-123", tool="toy_echo", service="toy")

    with pytest.raises(InvalidInputRequiredStateError):
        state.verify(sealed, subject=subject, tool=tool, service=service)


def test_expired_state_is_refused(state) -> None:
    sealed = state.seal(subject="user-123", tool="toy_echo", service="toy")
    state.clock_cell["now"] += 601  # type: ignore[attr-defined]

    with pytest.raises(InvalidInputRequiredStateError):
        state.verify(sealed, subject="user-123", tool="toy_echo", service="toy")


def test_garbage_state_is_refused(state) -> None:
    with pytest.raises(InvalidInputRequiredStateError):
        state.verify("not-a-token", subject="user-123", tool="toy_echo", service="toy")


def test_state_from_another_key_or_issuer_is_refused() -> None:
    cipher = Fernet(Fernet.generate_key())
    minted = InputRequiredState(cipher, issuer="https://a.example").seal(
        subject="u", tool="t", service="s"
    )

    with pytest.raises(InvalidInputRequiredStateError):
        InputRequiredState(cipher, issuer="https://b.example").verify(
            minted, subject="u", tool="t", service="s"
        )
    with pytest.raises(InvalidInputRequiredStateError):
        InputRequiredState(
            Fernet(Fernet.generate_key()), issuer="https://a.example"
        ).verify(minted, subject="u", tool="t", service="s")


# ---------------------------------------------------------------------------
# AuthorizationMiddleware's handling of an inbound request_state, with a fake
# request context so a state the transport would accept can be crafted
# directly (the integration tests above are stopped by the transport's own
# sealing before the broker's binding is ever consulted).
# ---------------------------------------------------------------------------


class _FakeFastMCPContext:
    def __init__(self, principal: Any, request_state: str | None) -> None:
        self._state = {"principal": principal}
        self.request_state = request_state

    async def get_state(self, key: str) -> Any:
        return self._state.get(key)

    async def set_state(
        self, key: str, value: Any, *, serializable: bool = True
    ) -> None:
        self._state[key] = value


class _FakeMiddlewareContext:
    def __init__(self, tool: str, fastmcp_context: _FakeFastMCPContext) -> None:
        self.message = mcp_types.CallToolRequestParams(name=tool, arguments={})
        self.fastmcp_context = fastmcp_context


class _CallNext:
    def __init__(self) -> None:
        self.called = False

    async def __call__(self, context: Any) -> ToolResult:
        self.called = True
        return ToolResult(content="ok")


@pytest.fixture
def middleware_with_state(policy):
    registry = ServiceRegistry()
    for name in ("toy", "other"):
        registry.register(
            ServiceSpec(
                name=name,
                prefix=name,
                url="http://backend.invalid/mcp",
                transport="http",
                required_permission="read_data",
                auth_type="none",
            )
        )
    clock = {"now": 1_000_000.0}
    state = InputRequiredState(
        Fernet(Fernet.generate_key()),
        issuer="https://broker.example",
        clock=lambda: clock["now"],
    )
    mw = authorization_middleware(registry, policy)
    mw.input_required_state = state
    return mw, state, clock


@pytest.mark.parametrize(
    ("sealed_for", "called_as"),
    [
        (("sub-abc", "toy_x", "toy"), ("sub-other", "toy_x")),
        (("sub-abc", "toy_x", "toy"), ("sub-abc", "toy_y")),
        (("sub-abc", "other_x", "other"), ("sub-abc", "toy_x")),
    ],
    ids=["principal", "tool", "service"],
)
async def test_middleware_refuses_a_state_sealed_for_another_binding(
    middleware_with_state, make_principal, audits, sealed_for, called_as
) -> None:
    mw, state, _ = middleware_with_state
    subject, tool, service = sealed_for
    token = state.seal(subject=subject, tool=tool, service=service)
    caller, called_tool = called_as
    context = _FakeMiddlewareContext(
        called_tool,
        _FakeFastMCPContext(make_principal(groups=["atlas"], subject=caller), token),
    )
    call_next = _CallNext()

    with pytest.raises(MCPError, match="Invalid or expired requestState"):
        await mw.on_call_tool(context, call_next)

    assert call_next.called is False


async def test_middleware_refuses_an_expired_state(
    middleware_with_state, make_principal, audits
) -> None:
    mw, state, clock = middleware_with_state
    token = state.seal(subject="sub-abc", tool="toy_x", service="toy")
    clock["now"] += 601
    context = _FakeMiddlewareContext(
        "toy_x",
        _FakeFastMCPContext(make_principal(groups=["atlas"]), token),
    )
    call_next = _CallNext()

    with pytest.raises(MCPError, match="Invalid or expired requestState"):
        await mw.on_call_tool(context, call_next)

    assert call_next.called is False


async def test_middleware_accepts_a_state_sealed_for_this_binding(
    middleware_with_state, make_principal, audits
) -> None:
    mw, state, _ = middleware_with_state
    token = state.seal(subject="sub-abc", tool="toy_x", service="toy")
    context = _FakeMiddlewareContext(
        "toy_x",
        _FakeFastMCPContext(make_principal(groups=["atlas"]), token),
    )
    call_next = _CallNext()

    await mw.on_call_tool(context, call_next)

    assert call_next.called is True


async def test_middleware_passes_through_a_state_it_did_not_seal(
    middleware_with_state, make_principal, audits
) -> None:
    """A backend's own multi-round-trip continuation is relayed, not judged."""
    mw, _, _ = middleware_with_state
    context = _FakeMiddlewareContext(
        "toy_x",
        _FakeFastMCPContext(make_principal(groups=["atlas"]), "backend-state"),
    )
    call_next = _CallNext()

    await mw.on_call_tool(context, call_next)

    assert call_next.called is True


class _AskingCallNext:
    """A tool that answers its first leg with an input-required result of its own."""

    async def __call__(self, context: Any) -> ToolResult:
        return InputRequiredToolResult(
            mcp_types.InputRequiredResult(
                input_requests={
                    "confirm_action": mcp_types.ElicitRequest(
                        params=mcp_types.ElicitRequestFormParams(
                            message="Go ahead?",
                            requested_schema={"type": "object", "properties": {}},
                        )
                    )
                },
                request_state="tool-state",
            )
        )


async def test_a_tool_asking_for_input_is_audited_as_input_required(
    middleware_with_state, make_principal, audits
) -> None:
    """A leg that only asks the user is not a success: nothing ran yet."""
    mw, _, _ = middleware_with_state
    context = _FakeMiddlewareContext(
        "toy_x", _FakeFastMCPContext(make_principal(groups=["atlas"]), None)
    )

    result = await mw.on_call_tool(context, _AskingCallNext())

    assert isinstance(result, InputRequiredToolResult)
    [record] = audits
    assert record.outcome == "input_required"
    assert record.action == "toy_x"
    assert record.error is None
    assert record.duration_ms is not None
    # Not metered: the leg produced no result to measure.
    assert record.result_bytes is None
