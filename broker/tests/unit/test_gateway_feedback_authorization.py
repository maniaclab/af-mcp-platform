"""How the gateway's own feedback tools (#587) are gated: the builtin service's per-tool permission map and the tools' action types, in the registry and in both middlewares."""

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

from af_mcp_broker.authorization import PERMISSIONS, EntitlementPolicy, get_action_type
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
    USER_FEEDBACK_TOOL_NAMES,
    WHOAMI_TOOL_NAME,
    ServiceRegistry,
)


@pytest.fixture
def registry() -> ServiceRegistry:
    return ServiceRegistry()


@pytest.fixture
def policy() -> EntitlementPolicy:
    return EntitlementPolicy(
        group_permissions={
            "reporters": ["report_feedback"],
            "triage": ["report_feedback", "manage_feedback"],
            "__authenticated__": [],
        }
    )


def _builtin(registry: ServiceRegistry) -> Any:
    spec = registry.get(BUILTIN_SERVICE_NAME)
    assert spec is not None
    return spec


# ---------------------------------------------------------------------------
# Registry: the builtin service's per-tool map
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("permission", ["report_feedback", "manage_feedback"])
def test_feedback_permissions_are_builtin(permission: str) -> None:
    """Built in, so a deployment granting them needs no custom_permissions entry."""
    assert permission in PERMISSIONS


@pytest.mark.parametrize("tool", sorted(USER_FEEDBACK_TOOL_NAMES))
def test_user_feedback_tools_require_report_feedback(
    registry: ServiceRegistry, tool: str
) -> None:
    assert registry.required_permission_for(tool, _builtin(registry)) == (
        "report_feedback"
    )


@pytest.mark.parametrize("tool", sorted(ADMIN_FEEDBACK_TOOL_NAMES))
def test_admin_feedback_tools_require_manage_feedback(
    registry: ServiceRegistry, tool: str
) -> None:
    assert registry.required_permission_for(tool, _builtin(registry)) == (
        "manage_feedback"
    )


def test_the_diagnostic_tools_stay_open_to_every_caller(
    registry: ServiceRegistry,
) -> None:
    assert (
        registry.required_permission_for(WHOAMI_TOOL_NAME, _builtin(registry))
        == "__none__"
    )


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
def test_feedback_tools_resolve_their_own_action_type(
    registry: ServiceRegistry, policy: EntitlementPolicy, tool: str, action_type: str
) -> None:
    """Read and write tools share each permission, so the permission's own
    action type cannot tell them apart."""
    spec = _builtin(registry)
    permission = registry.required_permission_for(tool, spec)
    declared = spec.tool_action_types.get(tool)
    assert (
        get_action_type(spec.name, tool, permission, policy, declared=declared)
        == action_type
    )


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
        for name in sorted(USER_FEEDBACK_TOOL_NAMES | ADMIN_FEEDBACK_TOOL_NAMES)
    ]

    async def _call_next(_context: Any) -> list[Tool]:
        return tools

    return {tool.name for tool in await mw.on_list_tools(context, _call_next)}


async def test_a_feedback_manager_with_a_pat_sees_every_feedback_tool(
    registry, policy, make_principal
) -> None:
    """Agents hold PATs (OAuth discovery mints one too), so a PAT triages."""
    principal = make_principal(groups=["triage"], token_id="pat-lookup-1")
    assert await _listed(registry, policy, principal) == (
        USER_FEEDBACK_TOOL_NAMES | ADMIN_FEEDBACK_TOOL_NAMES
    )


async def test_a_pat_narrowed_without_manage_feedback_sees_no_admin_tool(
    registry, policy, make_principal
) -> None:
    principal = make_principal(
        groups=["triage"],
        token_id="pat-lookup-1",
        permission_grant=frozenset({"report_feedback"}),
    )
    assert await _listed(registry, policy, principal) == USER_FEEDBACK_TOOL_NAMES


async def test_a_reporter_sees_only_the_user_tools(
    registry, policy, make_principal
) -> None:
    principal = make_principal(groups=["reporters"])
    assert await _listed(registry, policy, principal) == USER_FEEDBACK_TOOL_NAMES


async def test_a_caller_without_report_feedback_sees_no_feedback_tool(
    registry, policy, make_principal
) -> None:
    assert await _listed(registry, policy, make_principal(groups=[])) == set()


# ---------------------------------------------------------------------------
# AuthorizationMiddleware: the call-time check
# ---------------------------------------------------------------------------


async def test_a_pat_with_manage_feedback_calls_an_admin_tool(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    principal = make_principal(groups=["triage"], token_id="pat-lookup-1")
    call_next = _CallNextRecorder(result=ToolResult(content=[]))

    await mw.on_call_tool(
        _call_tool_context(ADMIN_LIST_FEEDBACK_TOOL_NAME, {}, principal), call_next
    )

    assert call_next.called is True
    assert captured_audits[-1].action_type == "read"


async def test_a_pat_narrowed_without_manage_feedback_is_denied(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    principal = make_principal(
        groups=["triage"],
        token_id="pat-lookup-1",
        permission_grant=frozenset({"report_feedback"}),
    )
    call_next = _CallNextRecorder()

    with pytest.raises(AuthorizationError, match="manage_feedback"):
        await mw.on_call_tool(
            _call_tool_context(ADMIN_UPDATE_FEEDBACK_TOOL_NAME, {}, principal),
            call_next,
        )

    assert call_next.called is False


async def test_a_caller_without_report_feedback_cannot_report(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)

    with pytest.raises(AuthorizationError, match="report_feedback"):
        await mw.on_call_tool(
            _call_tool_context(
                REPORT_FEEDBACK_TOOL_NAME, {}, make_principal(groups=[])
            ),
            _CallNextRecorder(),
        )


async def test_a_reporter_with_a_pat_reports_as_a_state_change(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    principal = make_principal(groups=["reporters"], token_id="pat-lookup-1")
    call_next = _CallNextRecorder(result=ToolResult(content=[]))

    await mw.on_call_tool(
        _call_tool_context(REPORT_FEEDBACK_TOOL_NAME, {}, principal), call_next
    )

    assert call_next.called is True
    assert captured_audits[-1].action_type == "state_change"
