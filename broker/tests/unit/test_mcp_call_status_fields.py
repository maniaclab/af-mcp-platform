"""The statuses and backend version an audit record carries for a tool call (#688)."""

from __future__ import annotations

from typing import Any

import pytest
from broker_state_helpers import authorization_middleware
from fastmcp.exceptions import AuthorizationError, ToolError
from fastmcp.tools.base import ToolResult
from mcp_middleware_authorization_support import (  # noqa: F401
    _call_tool_context,
    _CallNextRecorder,
    _rate_limited_middleware,
    captured_audits_fixture,
    policy_fixture,
    registry_fixture,
)

from af_mcp_broker.authorization import RateLimitRule
from af_mcp_broker.backend_errors import current_backend_call, observe_backend_call


class _ObservingCallNext:
    """A ``call_next`` that, like the backend client, records what it saw of the backend on the call's observation, then returns or raises."""

    def __init__(
        self,
        *,
        upstream_status: int | None = None,
        backend_version: str | None = None,
        result: Any = None,
        error: Exception | None = None,
    ) -> None:
        self._upstream_status = upstream_status
        self._backend_version = backend_version
        self._result = result
        self._error = error

    async def __call__(self, context: Any) -> Any:
        observed = current_backend_call()
        assert observed is not None
        observed.upstream_status = self._upstream_status
        observed.backend_version = self._backend_version
        if self._error is not None:
            raise self._error
        return self._result


def test_a_call_is_observed_from_the_context_that_started_it() -> None:
    started = observe_backend_call()

    assert current_backend_call() is started
    assert (started.upstream_status, started.backend_version) == (None, None)


async def test_a_failed_call_carries_the_backends_status_and_version(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    context = _call_tool_context(
        "rucio_list_dids", {}, make_principal(groups=["atlas"])
    )
    call_next = _ObservingCallNext(
        upstream_status=503,
        backend_version="1.4.2",
        error=ToolError("upstream failed"),
    )

    with pytest.raises(ToolError):
        await mw.on_call_tool(context, call_next)

    (record,) = captured_audits
    assert record.outcome == "error"
    assert record.upstream_status == 503
    assert record.backend_version == "1.4.2"
    # The call's answer to the client is a tool error, not an HTTP status.
    assert record.status_code is None


async def test_a_tool_reported_failure_carries_the_version_but_no_status(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    context = _call_tool_context(
        "rucio_list_dids", {}, make_principal(groups=["atlas"])
    )
    call_next = _ObservingCallNext(
        backend_version="1.4.2",
        result=ToolResult(content=[], is_error=True),
    )

    await mw.on_call_tool(context, call_next)

    (record,) = captured_audits
    assert record.error_class == "tool_reported"
    assert record.upstream_status is None
    assert record.backend_version == "1.4.2"


async def test_a_successful_call_carries_the_backend_version_only(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    context = _call_tool_context(
        "rucio_list_dids", {}, make_principal(groups=["atlas"])
    )
    call_next = _ObservingCallNext(
        backend_version="1.4.2", result=ToolResult(content=[])
    )

    await mw.on_call_tool(context, call_next)

    (record,) = captured_audits
    assert record.outcome == "success"
    assert (record.status_code, record.upstream_status) == (None, None)
    assert record.backend_version == "1.4.2"


async def test_a_backend_that_reports_no_version_leaves_it_null(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    context = _call_tool_context(
        "rucio_list_dids", {}, make_principal(groups=["atlas"])
    )

    await mw.on_call_tool(context, _ObservingCallNext(result=ToolResult(content=[])))

    assert captured_audits[0].backend_version is None


async def test_a_denied_call_carries_the_403_it_maps_to_and_no_backend_fields(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    context = _call_tool_context("rucio_list_dids", {}, make_principal(groups=[]))
    call_next = _CallNextRecorder()

    with pytest.raises(AuthorizationError):
        await mw.on_call_tool(context, call_next)

    (record,) = captured_audits
    assert record.outcome == "denied"
    assert record.status_code == 403
    assert (record.upstream_status, record.backend_version) == (None, None)
    assert call_next.called is False


async def test_a_rate_limited_call_carries_the_429_it_maps_to(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = _rate_limited_middleware(
        registry, policy, RateLimitRule(1, 60, tool="rucio_*")
    )
    context = _call_tool_context(
        "rucio_list_dids", {}, make_principal(groups=["atlas"])
    )
    await mw.on_call_tool(context, _CallNextRecorder(result=ToolResult(content=[])))

    with pytest.raises(ToolError):
        await mw.on_call_tool(context, _CallNextRecorder())

    assert [r.status_code for r in captured_audits] == [None, 429]
