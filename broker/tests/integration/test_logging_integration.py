"""Integration tests for the area ``test_logging.py`` covers; the unit tests live in ``unit/test_logging.py``."""

from __future__ import annotations

import json
import logging
import logging.config
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import structlog
from fastmcp import Client, FastMCP
from fastmcp.exceptions import PromptError, ResourceError, ToolError
from mcp import MCPError

import af_mcp_broker
from af_mcp_broker.logging import AUDIT_LOGGER_NAME, configure_logging

if TYPE_CHECKING:
    from collections.abc import Iterator


# ---------------------------------------------------------------------------
# uvicorn lifecycle lines
# ---------------------------------------------------------------------------

UVICORN_LOG_CONFIG = Path(af_mcp_broker.__file__).parent / "uvicorn_log_config.json"


@pytest.fixture
def restore_uvicorn_logging() -> Iterator[None]:
    """Undo ``uvicorn_log_config.json``'s changes to the uvicorn loggers."""
    names = ("uvicorn", "uvicorn.error", "uvicorn.access")
    saved = [
        (lg, lg.handlers[:], lg.level, lg.propagate)
        for lg in map(logging.getLogger, names)
    ]
    yield
    for lg, handlers, level, propagate in saved:
        lg.handlers = handlers
        lg.setLevel(level)
        lg.propagate = propagate


def test_uvicorn_lifecycle_lines_are_json_with_the_broker_line_shape(
    capsys: pytest.CaptureFixture[str], restore_uvicorn_logging: None
) -> None:
    logging.config.dictConfig(json.loads(UVICORN_LOG_CONFIG.read_text()))

    logging.getLogger("uvicorn.error").info("Application startup complete.")
    logging.getLogger("uvicorn.error").info("Started server process [%d]", 7)

    captured = capsys.readouterr()
    assert captured.err == ""
    records = [json.loads(line) for line in captured.out.splitlines()]
    assert [r["event"] for r in records] == [
        "Application startup complete.",
        "Started server process [7]",
    ]
    for record in records:
        assert record["logger"] == "uvicorn.error"
        assert record["level"] == "info"
        # ISO 8601 UTC, like every other broker line.
        assert record["timestamp"].endswith("Z")


def test_uvicorn_log_config_renders_exceptions_as_json(
    capsys: pytest.CaptureFixture[str], restore_uvicorn_logging: None
) -> None:
    logging.config.dictConfig(json.loads(UVICORN_LOG_CONFIG.read_text()))

    logging.getLogger("uvicorn.error").error(
        "Exception in ASGI application", exc_info=RuntimeError("boom")
    )

    [line] = capsys.readouterr().out.splitlines()
    record = json.loads(line)
    assert record["event"] == "Exception in ASGI application"
    assert "RuntimeError: boom" in record["exception"]


def test_uvicorn_log_config_keeps_access_lines_off(
    capsys: pytest.CaptureFixture[str], restore_uvicorn_logging: None
) -> None:
    """``configure_logging`` holds ``uvicorn.access`` at WARNING once the app is up (the broker's ``http.request.*`` lines carry the same facts and more); the config must not log them in the window before that."""
    logging.config.dictConfig(json.loads(UVICORN_LOG_CONFIG.read_text()))

    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET", "/", "1.1", 200
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


# ---------------------------------------------------------------------------
# fastmcp's per-call error lines
# ---------------------------------------------------------------------------


@pytest.fixture
def restore_broker_logging() -> Iterator[None]:
    """Undo ``configure_logging``'s changes to the root and fastmcp loggers and to structlog."""
    loggers = [logging.getLogger(name) for name in ("", "fastmcp", AUDIT_LOGGER_NAME)]
    saved = [(lg, lg.handlers[:], lg.level, lg.propagate) for lg in loggers]
    structlog_config = structlog.get_config()
    yield
    for lg, handlers, level, propagate in saved:
        lg.handlers = handlers
        lg.setLevel(level)
        lg.propagate = propagate
    structlog.configure(**structlog_config)


def _failing_server(exc: Exception) -> FastMCP:
    """A server whose one tool, resource and prompt each raise *exc*."""
    server = FastMCP(name="failing")

    @server.tool
    def fail_tool() -> str:
        raise exc

    @server.resource("data://fail")
    def fail_resource() -> str:
        raise exc

    @server.prompt
    def fail_prompt() -> str:
        raise exc

    return server


async def _call_each(client: Client) -> None:
    """Call the tool, read the resource and render the prompt, each of which fails."""
    with pytest.raises(ToolError):
        await client.call_tool("fail_tool", {})
    with pytest.raises(MCPError):
        await client.read_resource("data://fail")
    with pytest.raises(MCPError):
        await client.get_prompt("fail_prompt")


def _fastmcp_server_lines(out: str) -> list[dict[str, Any]]:
    records = [json.loads(line) for line in out.splitlines()]
    return [r for r in records if r["logger"] == "fastmcp.server.server"]


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(ToolError("Feedback report not found."), id="ToolError"),
        pytest.param(ResourceError("No such data."), id="ResourceError"),
        pytest.param(PromptError("No such prompt."), id="PromptError"),
    ],
)
async def test_expected_fastmcp_errors_log_no_error_line(
    exc: Exception,
    capsys: pytest.CaptureFixture[str],
    restore_broker_logging: None,
) -> None:
    """A tool, resource or prompt that raises a fastmcp error on purpose (not found, refused) is an expected outcome the audit line already records, so fastmcp's own ``Error calling tool`` line (an ``error`` with a prose event name) is dropped."""
    configure_logging("INFO", audit_log_file="-")

    async with Client(_failing_server(exc)) as client:
        await _call_each(client)

    assert _fastmcp_server_lines(capsys.readouterr().out) == []


async def test_unexpected_exceptions_still_log_at_error(
    capsys: pytest.CaptureFixture[str], restore_broker_logging: None
) -> None:
    """An exception a tool, resource or prompt did not mean to raise is a broker bug: fastmcp's line for it stays at ``error``, with the traceback."""
    configure_logging("INFO", audit_log_file="-")

    async with Client(_failing_server(RuntimeError("boom"))) as client:
        await _call_each(client)

    lines = _fastmcp_server_lines(capsys.readouterr().out)
    assert [(r["event"], r["level"]) for r in lines] == [
        ("Error calling tool 'fail_tool'", "error"),
        ("Error reading resource 'data://fail'", "error"),
        ("Error rendering prompt 'fail_prompt'", "error"),
    ]
    assert all("RuntimeError: boom" in r["exception"] for r in lines)
