"""Integration test: the request id is bound before the bearer token is checked (L1)."""

from __future__ import annotations

import io
import json
import logging
from typing import TYPE_CHECKING, Any

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from shelf_mcp.observability import JsonFormatter
from shelf_mcp.server import create_app

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.asyncio


@pytest.fixture
def log_stream() -> Iterator[io.StringIO]:
    """The stream the server's JSON log lines are written to."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.addHandler(handler)
    previous_level = root.level
    root.setLevel(logging.INFO)
    yield stream
    root.removeHandler(handler)
    root.setLevel(previous_level)


async def test_rejected_token_lines_carry_the_request_id(
    log_stream: io.StringIO,
) -> None:
    def broker_down(request: httpx2.Request) -> httpx2.Response:
        msg = "broker unreachable"
        raise httpx2.ConnectError(msg, request=request)

    app = create_app(
        jwks_uri="https://broker.example.org/jwks",
        issuer="https://broker.example.org",
        audience="shelf-mcp",
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(broker_down)),
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.encode({"sub": "x"}, key, algorithm="RS256", headers={"kid": "k1"})

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://shelf"
    ) as client:
        response = await client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token}", "X-Request-ID": "abc"},
            json={},
        )

    assert response.status_code == 401
    lines: list[dict[str, Any]] = [
        json.loads(line) for line in log_stream.getvalue().splitlines()
    ]
    # The test client's own request line is not the server's.
    lines = [line for line in lines if line["logger"].startswith("shelf_mcp")]
    # The verifier's JWKS failure and the access line are both written for this request.
    assert {line["event"] for line in lines} >= {"jwks.fetch_failed", "http.request"}
    assert [line.get("request_id") for line in lines] == ["abc"] * len(lines)
