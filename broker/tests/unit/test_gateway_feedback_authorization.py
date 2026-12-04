"""How the gateway's own feedback tools (#587) are gated: the builtin service's per-tool permission map, their action types, and the interactive-login requirement on the admin tools, in the registry and in both middlewares."""

from __future__ import annotations

from typing import Any

import pytest
from broker_state_helpers import authorization_middleware, entitlement_middleware
from fastmcp.exceptions import AuthorizationError
from fastmcp.tools.base import Tool, ToolResult
from mcp_middleware_authorization_support import (  # noqa: F401
    _call_tool_context,
    _CallNextRecorder,
    _FakeFastMCPContext,
    _FakeMiddlewareContext,
    captured_audits_fixture,
)

from af_mcp_broker.authorization import PERMISSIONS, EntitlementPolicy
from af_mcp_broker.constants import BUILTIN_SERVICE_NAME
from af_mcp_broker.service_registry import (
    ADD_FEEDBACK_FOLLOWUP_TOOL_NAME,
    ADMIN_FEEDBACK_TOOL_NAMES,
    ADMIN_GET_FEEDBACK_TOOL_NAME,
    ADMIN_LIST_FEEDBACK_TOOL_NAME,
    ADMIN_UPDATE_FEEDBACK_TOOL_NAME,
    GET_FEEDBACK_TOOL_NAME,
    LIST_FEEDBACK_TOOL_NAME,
    REPORT_FEEDBACK_TOOL_NAME,
    WHOAMI_TOOL_NAME,
    ServiceRegistry,
)

USER_FEEDBACK_TOOL_NAMES = (
    REPORT_FEEDBACK_TOOL_NAME,
    GET_FEEDBACK_TOOL_NAME,
    LIST_FEEDBACK_TOOL_NAME,
    ADD_FEEDBACK_FOLLOWUP_TOOL_NAME,
)


@pytest.fixture
def registry() -> ServiceRegistry:
    return ServiceRegistry()


@pytest.fixture
def policy() -> EntitlementPolicy:
    return EntitlementPolicy(
        group_permissions={"triage": ["manage_feedback"], "__authenticated__": []}
    )


def _builtin(registry: ServiceRegistry) -> Any:
    spec = registry.get(BUILTIN_SERVICE_NAME)
    assert spec is not None
    return spec


# ---------------------------------------------------------------------------
# Registry: the builtin service's per-tool map
# ---------------------------------------------------------------------------


def test_manage_feedback_is_a_builtin_permission() -> None:
    """Built in, so a deployment granting it needs no custom_permissions entry."""
    assert "manage_feedback" in PERMISSIONS


@pytest.mark.parametrize("tool", sorted(ADMIN_FEEDBACK_TOOL_NAMES))
def test_admin_feedback_tools_require_manage_feedback(
    registry: ServiceRegistry, tool: str
) -> None:
    assert registry.required_permission_for(tool, _builtin(registry)) == (
        "manage_feedback"
    )


@pytest.mark.parametrize("tool", [*USER_FEEDBACK_TOOL_NAMES, WHOAMI_TOOL_NAME])
def test_other_gateway_tools_stay_open_to_every_caller(
    registry: ServiceRegistry, tool: str
) -> None:
    assert registry.required_permission_for(tool, _builtin(registry)) == "__none__"


@pytest.mark.parametrize(
    ("tool", "action_type"),
    [
        (REPORT_FEEDBACK_TOOL_NAME, "state_change"),
        (ADD_FEEDBACK_FOLLOWUP_TOOL_NAME, "state_change"),
        (ADMIN_UPDATE_FEEDBACK_TOOL_NAME, "state_change"),
        (GET_FEEDBACK_TOOL_NAME, "read"),
        (LIST_FEEDBACK_TOOL_NAME, "read"),
        (ADMIN_GET_FEEDBACK_TOOL_NAME, "read"),
        (ADMIN_LIST_FEEDBACK_TOOL_NAME, "read"),
    ],
)
def test_feedback_tools_declare_their_action_type(
    registry: ServiceRegistry, tool: str, action_type: str
) -> None:
    """The admin read and write tools share manage_feedback, so the
    permission's own action type cannot tell them apart."""
    assert _builtin(registry).tool_action_types.get(tool, "read") == action_type


def test_only_admin_feedback_tools_are_interactive_only(
    registry: ServiceRegistry,
) -> None:
    assert _builtin(registry).interactive_only_tools == ADMIN_FEEDBACK_TOOL_NAMES


# ---------------------------------------------------------------------------
# EntitlementMiddleware: who sees which feedback tools
# ---------------------------------------------------------------------------


async def _listed(registry: ServiceRegistry, policy: EntitlementPolicy, principal):  # type: ignore[no-untyped-def]
    mw = entitlement_middleware(registry, policy)
    context = _FakeMiddlewareContext(
        None, _FakeFastMCPContext({"principal": principal})
    )
    tools = [
        Tool(name=name, parameters={"type": "object", "properties": {}})
        for name in (*USER_FEEDBACK_TOOL_NAMES, *sorted(ADMIN_FEEDBACK_TOOL_NAMES))
    ]

    async def _call_next(_context: Any) -> list[Tool]:
        return tools

    return {tool.name for tool in await mw.on_list_tools(context, _call_next)}


async def test_feedback_manager_with_a_jwt_sees_every_feedback_tool(
    registry, policy, make_principal
) -> None:
    listed = await _listed(registry, policy, make_principal(groups=["triage"]))
    assert listed == {*USER_FEEDBACK_TOOL_NAMES, *ADMIN_FEEDBACK_TOOL_NAMES}


async def test_feedback_manager_with_a_pat_sees_no_admin_tool(
    registry, policy, make_principal
) -> None:
    principal = make_principal(
        groups=["triage"], token_id="pat-lookup-1", auth_method="pat"
    )
    assert await _listed(registry, policy, principal) == set(USER_FEEDBACK_TOOL_NAMES)


async def test_caller_without_manage_feedback_sees_only_user_tools(
    registry, policy, make_principal
) -> None:
    assert await _listed(registry, policy, make_principal(groups=[])) == set(
        USER_FEEDBACK_TOOL_NAMES
    )


# ---------------------------------------------------------------------------
# AuthorizationMiddleware: the call-time check
# ---------------------------------------------------------------------------


async def test_pat_call_to_an_admin_tool_is_refused_even_with_the_permission(
    registry, policy, make_principal, captured_audits
) -> None:
    """Authentication method and authorization are separate: holding
    manage_feedback through a PAT is not enough."""
    mw = authorization_middleware(registry, policy)
    principal = make_principal(
        groups=["triage"], token_id="pat-lookup-1", auth_method="pat"
    )
    call_next = _CallNextRecorder()

    with pytest.raises(AuthorizationError) as excinfo:
        await mw.on_call_tool(
            _call_tool_context(ADMIN_LIST_FEEDBACK_TOOL_NAME, {}, principal),
            call_next,
        )

    assert call_next.called is False
    [record] = captured_audits
    assert record.outcome == "denied"
    assert record.error == "interactive_login_required"
    assert str(excinfo.value) == (
        f"Authorization denied: {ADMIN_LIST_FEEDBACK_TOOL_NAME} requires an "
        "interactive login; a personal access token cannot call it. "
        f"(audit_id: {record.audit_id})"
    )


async def test_jwt_call_to_an_admin_tool_with_the_permission_runs(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    call_next = _CallNextRecorder(result=ToolResult(content=[]))

    await mw.on_call_tool(
        _call_tool_context(
            ADMIN_LIST_FEEDBACK_TOOL_NAME, {}, make_principal(groups=["triage"])
        ),
        call_next,
    )

    assert call_next.called is True
    assert captured_audits[-1].action_type == "read"


async def test_jwt_call_to_an_admin_tool_without_the_permission_is_denied(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)

    with pytest.raises(AuthorizationError, match="manage_feedback"):
        await mw.on_call_tool(
            _call_tool_context(
                ADMIN_UPDATE_FEEDBACK_TOOL_NAME, {}, make_principal(groups=[])
            ),
            _CallNextRecorder(),
        )


async def test_pat_call_to_a_user_feedback_tool_runs_as_a_state_change(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    principal = make_principal(groups=[], token_id="pat-lookup-1", auth_method="pat")
    call_next = _CallNextRecorder(result=ToolResult(content=[]))

    await mw.on_call_tool(
        _call_tool_context(REPORT_FEEDBACK_TOOL_NAME, {}, principal), call_next
    )

    assert call_next.called is True
    assert captured_audits[-1].action_type == "state_change"
