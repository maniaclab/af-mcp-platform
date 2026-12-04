"""Settings parsing and the pass rule for the e2e flow in tests/e2e/test_mcp_flow.py."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from mcp.types import TextContent

if TYPE_CHECKING:
    from fastmcp.client.client import CallToolResult
    from mcp.types import ContentBlock


class BearerToken:
    """A bearer token that never appears in a repr, a str or a traceback.

    pytest prints a failing fixture's arguments in its traceback, so a plain
    ``str`` token would be written to the operator's terminal and CI logs.
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value: Final = value

    def __repr__(self) -> str:
        return "BearerToken('<redacted>')"

    __str__ = __repr__

    def authorization_header(self) -> dict[str, str]:
        """The Authorization header that presents this token."""
        return {"Authorization": f"Bearer {self._value}"}


def broker_origin(configured: str) -> str:
    """The broker's base URL from either it or its /mcp endpoint URL.

    Operators copy the MCP endpoint from their client config, which ends in
    /mcp/; the flow appends /mcp/ itself, so a trailing /mcp is dropped.
    """
    url = configured.rstrip("/")
    return url.removesuffix("/mcp")


def _has_content(block: ContentBlock) -> bool:
    # A text block with no text carries nothing; any other block (image,
    # audio, resource) is content by being there.
    return not isinstance(block, TextContent) or bool(block.text)


def tool_call_failure(tool: str, result: CallToolResult) -> str | None:
    """Why a tools/call result fails the flow, or None when it passes.

    The call passes when it is not an error and returns some content: parsed
    structured content (``result.data``) or at least one non-empty content
    block. A tool with no output schema returns only text blocks, which
    leaves ``result.data`` empty, so text alone is enough.
    """
    texts = [block.text for block in result.content if isinstance(block, TextContent)]
    if result.is_error:
        return f"tools/call {tool} returned an error: {' '.join(texts) or '<no text>'}"
    if result.data or any(_has_content(block) for block in result.content):
        return None
    return (
        f"tools/call {tool} returned no content: data={result.data!r}, "
        f"{len(result.content)} content block(s), none with content"
    )
