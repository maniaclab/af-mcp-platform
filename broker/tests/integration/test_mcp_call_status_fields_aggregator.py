"""A tool call through a real aggregator records the backend's status and version on its audit line and usage event (#688)."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

import pytest
from broker_state_helpers import aggregator_inputs
from conftest import (
    make_claims,
    run_aggregator_async,
    run_inprocess_asgi_app,
)
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from af_mcp_broker.authorization import EntitlementPolicy
from af_mcp_broker.credentials import CredentialRegistry
from af_mcp_broker.mcp.aggregator import build_aggregator
from af_mcp_broker.service_registry import ServiceRegistry, ServiceSpec
from af_mcp_broker.usage import InMemoryUsageStore

if TYPE_CHECKING:
    from collections.abc import Callable

_BACKEND_VERSION = "7.8.9"
_AUDIT_ID = re.compile(r"\(audit_id: ([0-9a-f-]{36})\)")


class _FailingBackend:
    """Wraps a real MCP backend, answering ``tools/call`` with HTTP 503 and passing everything else through."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        chunks = []
        more = True
        while more:
            message = await receive()
            chunks.append(message.get("body", b""))
            more = message.get("more_body", False)
        raw = b"".join(chunks)
        if json.loads(raw).get("method") == "tools/call":
            await send(
                {
                    "type": "http.response.start",
                    "status": 503,
                    "headers": [(b"content-type", b"text/plain")],
                }
            )
            await send({"type": "http.response.body", "body": b"overloaded"})
            return
        replayed = False

        async def replay() -> Any:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": raw, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


def _backend() -> FastMCP:
    mcp = FastMCP(name="backend", version=_BACKEND_VERSION)

    @mcp.tool
    def ping() -> str:
        return "pong"

    @mcp.tool
    def boom() -> str:
        raise ToolError("boom from backend")

    return mcp


def _spec(url: str) -> ServiceSpec:
    return ServiceSpec(
        name="toy",
        prefix="toy",
        url=url,
        transport="http",
        required_permission="__none__",
        auth_type="none",
    )


@pytest.fixture
def call_tool(
    settings: Any, sig_key: Any, prime_jwks: Any, static_principal_cache: Any
) -> Callable[..., Any]:
    """Call *tool* on a backend built by *wrap*, returning ``(error_text_or_None, usage_store)``."""
    principal_cache, _directory = static_principal_cache
    prime_jwks([sig_key.jwk])
    token = sig_key.sign(make_claims())

    async def _call(tool: str, wrap: Callable[[Any], Any]) -> Any:
        usage_store = InMemoryUsageStore()
        app = wrap(_backend().http_app(path="/mcp"))
        async with run_inprocess_asgi_app(app) as backend_url:
            registry = ServiceRegistry()
            registry.register(_spec(f"{backend_url}/mcp"))
            mcp = build_aggregator(
                registry,
                settings,
                EntitlementPolicy(),
                CredentialRegistry(),
                **aggregator_inputs(usage_store=usage_store),
            )
            async with (
                run_aggregator_async(
                    mcp, path="/mcp", settings=settings, principal_cache=principal_cache
                ) as server,
                server.client(headers={"Authorization": f"Bearer {token}"}) as client,
            ):
                try:
                    result = await client.call_tool_mcp(tool, {})
                except ToolError as exc:
                    return str(exc), usage_store
                return "".join(getattr(c, "text", "") for c in result.content), (
                    usage_store
                )

    return _call


async def test_a_backend_that_answers_503_is_recorded_with_that_status_and_version(
    call_tool, audit_buffer
) -> None:
    text, usage_store = await call_tool("toy_ping", _FailingBackend)

    audit_id = _AUDIT_ID.search(text)
    assert audit_id is not None, text
    event = await usage_store.get_event(audit_id.group(1))
    assert event is not None
    assert event.outcome == "error"
    assert event.upstream_status == 503
    assert event.backend_version == _BACKEND_VERSION
    assert event.status_code is None
    (line,) = [
        entry
        for entry in audit_buffer.lines()
        if entry["audit_id"] == audit_id.group(1)
    ]
    assert line["upstream_status"] == 503
    assert line["backend_version"] == _BACKEND_VERSION
    assert line["status_code"] is None
    assert "overloaded" not in json.dumps(line)


async def test_a_tool_the_backend_reports_failed_has_a_version_and_no_upstream_status(
    call_tool, audit_buffer
) -> None:
    text, usage_store = await call_tool("toy_boom", lambda app: app)

    audit_id = _AUDIT_ID.search(text)
    assert audit_id is not None, text
    event = await usage_store.get_event(audit_id.group(1))
    assert event is not None
    assert event.outcome == "error"
    assert event.upstream_status is None
    assert event.backend_version == _BACKEND_VERSION


async def test_a_successful_call_records_the_backend_version(
    call_tool, audit_buffer
) -> None:
    await call_tool("toy_ping", lambda app: app)

    (line,) = [e for e in audit_buffer.lines() if e["action"] == "toy_ping"]
    assert line["outcome"] == "success"
    assert line["backend_version"] == _BACKEND_VERSION
    assert line["upstream_status"] is None
