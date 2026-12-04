"""The backend client ``build_client`` returns is bounded by ``ServiceSpec.timeout_seconds`` on connect and initialize, not only on later requests (issue #386).

An initialize handshake that times out is classified as "timeout", not
"unavailable" (issue #589).

The suite-wide ``_bound_client_timeouts`` fixture defaults ``init_timeout`` and
``timeout`` on every ``fastmcp.Client``; it is disabled here so only the
production bounds are in effect.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from conftest import run_inprocess_asgi_app
from fastmcp import Client

from af_mcp_broker.backend_client import build_client, classify_failure
from af_mcp_broker.service_registry import ServiceSpec

_SERVICE_TIMEOUT_SECONDS = 1.0
# Well past the service timeout, far below the unbounded keep-alive case, so a regression fails by deadline rather than by
# hanging the suite.
_MAX_CONNECT_SECONDS = 5.0
# The initialize deadline is far shorter than the per-request timeout (which
# also sets httpx2's read timeout), so fastmcp's ``fail_after(init_timeout)``
# around the handshake is the only timeout that can fire.
_INIT_TIMEOUT_SECONDS = 0.5
_REQUEST_TIMEOUT_SECONDS = 30.0


@pytest.fixture(autouse=True)
def _bound_client_timeouts() -> None:
    """Override the suite-wide Client timeout defaults with nothing."""


async def keepalive_only_backend(scope: Any, receive: Any, send: Any) -> None:
    """ASGI app that answers every request with an event stream carrying only keep-alive comments, never a JSON-RPC reply."""
    if scope["type"] == "lifespan":
        # run_asgi_lifespan (the in-process harness) requires the handshake.
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            else:
                await send({"type": "lifespan.shutdown.complete"})
                return
    if scope["type"] != "http":
        return
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"text/event-stream")],
        }
    )
    while True:
        await send(
            {"type": "http.response.body", "body": b": ping\n\n", "more_body": True}
        )
        try:
            message = await asyncio.wait_for(receive(), timeout=0.2)
        except TimeoutError:
            continue
        if message["type"] == "http.disconnect":
            return


async def silent_backend(scope: Any, receive: Any, send: Any) -> None:
    """ASGI app that reads each request and never sends a response, so the initialize handshake never completes."""
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            else:
                await send({"type": "lifespan.shutdown.complete"})
                return
    if scope["type"] != "http":
        return
    while (await receive())["type"] != "http.disconnect":
        pass


def _spec(url: str) -> ServiceSpec:
    return ServiceSpec(
        name="stalled",
        prefix="stalled",
        url=url,
        transport="http",
        required_permission="__none__",
        auth_type="none",
        timeout_seconds=_SERVICE_TIMEOUT_SECONDS,
    )


async def _seconds_to_fail_connecting(app: Any) -> float:
    async with run_inprocess_asgi_app(app) as base_url:
        client = build_client(_spec(f"{base_url}/mcp"))
        started = time.monotonic()
        try:
            async with asyncio.timeout(_MAX_CONNECT_SECONDS):
                await client.__aenter__()
        except Exception:  # noqa: BLE001
            # Which exception is irrelevant; only how long it took.
            return time.monotonic() - started
        pytest.fail("connected to a backend that never answers")


async def test_http_backend_that_only_sends_keepalives_fails_within_service_timeout() -> (
    None
):
    elapsed = await _seconds_to_fail_connecting(keepalive_only_backend)

    assert elapsed < 2 * _SERVICE_TIMEOUT_SECONDS + 1


def _cause_chain(exc: BaseException) -> list[BaseException]:
    chain = [exc]
    while chain[-1].__cause__ is not None:
        chain.append(chain[-1].__cause__)
    return chain


async def test_initialize_handshake_timeout_classifies_as_timeout() -> None:
    async with run_inprocess_asgi_app(silent_backend) as base_url:
        # build_client's transport (the production httpx2 factory), with the
        # initialize deadline split from the request timeout so only it fires.
        client = Client(
            build_client(_spec(f"{base_url}/mcp")).transport,
            timeout=_REQUEST_TIMEOUT_SECONDS,
            init_timeout=_INIT_TIMEOUT_SECONDS,
        )
        with pytest.raises(Exception) as excinfo:  # noqa: PT011
            async with asyncio.timeout(_MAX_CONNECT_SECONDS):
                await client.__aenter__()

    exc = excinfo.value
    init_failures = [
        e
        for e in _cause_chain(exc)
        if isinstance(e, RuntimeError)
        and str(e) == "Failed to initialize server session"
    ]
    assert init_failures, f"not an initialize failure: {exc!r}"
    # exceptiongroup < 1.3.2 replaced this cause with the task group's (None)
    # when fastmcp's catch() handler re-raised the leaf.
    assert isinstance(init_failures[0].__cause__, TimeoutError)
    assert classify_failure(exc, injected=False, skip_reason=None) == "timeout"
