"""The e2e flow's helpers: no secret in output, either URL form accepted, the call's pass rule."""

from __future__ import annotations

import pytest
from e2e_flow_support import BearerToken, broker_origin, tool_call_failure
from fastmcp.client.client import CallToolResult
from mcp.types import ContentBlock, TextContent


class TestBearerToken:
    def test_repr_and_str_hide_the_token(self) -> None:
        token = BearerToken("mcp_pat_abc_secretvalue")

        assert "secretvalue" not in repr(token)
        assert "secretvalue" not in str(token)
        assert repr(token) == "BearerToken('<redacted>')"

    def test_authorization_header_carries_the_token(self) -> None:
        token = BearerToken("mcp_pat_abc_secretvalue")

        assert token.authorization_header() == {
            "Authorization": "Bearer mcp_pat_abc_secretvalue"
        }


class TestBrokerOrigin:
    @pytest.mark.parametrize(
        "configured",
        [
            "https://mcp.example.org",
            "https://mcp.example.org/",
            "https://mcp.example.org/mcp",
            "https://mcp.example.org/mcp/",
        ],
    )
    def test_accepts_the_origin_or_the_mcp_endpoint(self, configured: str) -> None:
        assert broker_origin(configured) == "https://mcp.example.org"

    def test_keeps_a_path_prefix_before_mcp(self) -> None:
        assert broker_origin("https://example.org/af/mcp/") == "https://example.org/af"


class TestToolCallFailure:
    def test_structured_only_result_passes(self) -> None:
        result = CallToolResult(
            content=[],
            structured_content={"user": "alice"},
            meta=None,
            data={"user": "alice"},
        )

        assert tool_call_failure("svc_whoami", result) is None

    def test_text_only_result_passes(self) -> None:
        result = CallToolResult(
            content=[TextContent(type="text", text="alice")],
            structured_content=None,
            meta=None,
        )

        assert tool_call_failure("svc_whoami", result) is None

    @pytest.mark.parametrize(
        "content",
        [[], [TextContent(type="text", text="")]],
        ids=["no-blocks", "empty-text-block"],
    )
    def test_empty_result_fails_naming_the_tool(
        self, content: list[ContentBlock]
    ) -> None:
        result = CallToolResult(content=content, structured_content=None, meta=None)

        failure = tool_call_failure("svc_whoami", result)

        assert failure is not None
        assert "svc_whoami" in failure
        assert "no content" in failure

    def test_error_result_fails_with_the_error_text(self) -> None:
        result = CallToolResult(
            content=[TextContent(type="text", text="backend exploded")],
            structured_content=None,
            meta=None,
            is_error=True,
        )

        failure = tool_call_failure("svc_whoami", result)

        assert failure is not None
        assert "svc_whoami" in failure
        assert "backend exploded" in failure
