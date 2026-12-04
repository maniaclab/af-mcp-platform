#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["fastmcp>=4.0.4,<5", "jsonschema>=4"]
# ///
"""Audit a running MCP server's tools against the AF MCP design guide.

Connects with an MCP client, lists the tools, and reports the checklist items
that can be read off the wire. Item IDs match docs/mcp-design.md.
Items that need the source or the deployment (E3, E4, B2, B3, X3-X5, U1, U2,
U4, U5, U7, U8, L1-L4, P2-P5, G1, I1, T1) are not checked here.

Usage:
    # Streamable HTTP server; token read from the environment, never argv
    export MCP_BEARER_TOKEN=...
    uv run audit_tools.py --url http://localhost:8000/mcp --prefix rucio

    # stdio server
    uv run audit_tools.py --stdio "python -m my_server" --prefix my

    # Also exercise one tool with an input that must fail (E1, E2)
    uv run audit_tools.py --url ... --call my_get_thing \\
        --args-json '{"id": "does-not-exist"}' --expect-error

    # Check that a bad bearer gets HTTP 401 (X2)
    uv run audit_tools.py --url ... --check-401

    # With --url, an endpoint that speaks only the deprecated HTTP+SSE transport
    # is reported as an X1 MUST and nothing else is audited.

    # Check that a bare tools/list works with no initialize or session (X1)
    uv run audit_tools.py --url ... --check-stateless

Exit status is 1 when any MUST finding is reported, 0 when there are none, and
2 when the audit could not run (cannot connect, unknown --call tool).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shlex
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

import jsonschema  # type: ignore[import-untyped]  # the pixi dev env has no stubs for it
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
EXIT_ERROR = 2
SUMMARY_MAX_CHARS = 120
LISTING_VERBS = ("list_", "search_", "query_", "find_", "get_all")
LIMIT_PARAMS = {
    "limit",
    "max_results",
    "page_size",
    "cursor",
    "offset",
    "top",
    "max",
    "count",
    "n",
}
SECRET_PARAM_RE = re.compile(
    r"(password|passwd|secret|token|proxy|private_key|api_key|credential)",
    re.IGNORECASE,
)
# U6: identity must come from the verified token, not from an argument.
IDENTITY_PARAMS = {"user", "username", "user_name", "owner", "uid", "gid", "unixname"}
# U6: nor may an argument claim a privilege or name the acting user; the
# gateway authorizes the tool, the token names the actor.
PRIVILEGE_PARAMS = {
    "admin",
    "is_admin",
    "as_admin",
    "role",
    "roles",
    "permission",
    "permissions",
    "sudo",
    "impersonate",
    "as_user",
    "acting_user",
    "on_behalf_of",
    "run_as",
}
# U3: a credential in a result or error text.
CREDENTIAL_RE = re.compile(
    r"-----BEGIN [A-Z ]*(PRIVATE KEY|CERTIFICATE)-----"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*"
)
# N4: a tool list longer than this needs a stated reason.
MAX_TOOLS = 60
# O3: a record wider than this is a raw backend row, not a curated result.
MAX_RECORD_FIELDS = 30
# X1: how long and how many lines to read from a GET stream that never ends.
LEGACY_PROBE_TIMEOUT = 5
LEGACY_PROBE_LINES = 10
WRITE_HINTS = ("destructiveHint", "idempotentHint", "openWorldHint")


@dataclass(frozen=True)
class Finding:
    """One audit result row."""

    item: str
    level: str
    tool: str
    message: str


def _field(obj: Any, snake: str, camel: str) -> Any:
    """Read a tool field under either SDK naming (fastmcp 4 snake_case, older camelCase)."""
    if hasattr(obj, snake):
        return getattr(obj, snake)
    return getattr(obj, camel, None)


def _strip_prefix(name: str, prefix: str | None) -> str:
    """Return the tool name without its service prefix."""
    if prefix and name.startswith(f"{prefix}_"):
        return name[len(prefix) + 1 :]
    return name


def audit_tool(tool: Any, prefix: str | None) -> list[Finding]:
    """Check one listed tool against the wire-visible guide items."""
    out: list[Finding] = []
    name = tool.name

    def add(item: str, level: str, message: str) -> None:
        out.append(Finding(item, level, name, message))

    # N1: name shape and prefix
    if not NAME_RE.match(name):
        add("N1", "MUST", "name has characters outside A-Za-z0-9_.- or is too long")
    if prefix and not name.startswith(f"{prefix}_"):
        add("N1", "MUST", f"name does not start with the prefix '{prefix}_' (P1)")

    # N2/N3: description
    desc = (tool.description or "").strip()
    first = desc.splitlines()[0].strip() if desc else ""
    if not first:
        add("N2", "MUST", "no description")
    else:
        if len(first) > SUMMARY_MAX_CHARS:
            add(
                "N2",
                "MUST",
                f"first line is {len(first)} chars; lead with a one-line summary "
                f"of at most {SUMMARY_MAX_CHARS}",
            )
        if first.lower().replace(" ", "_").rstrip(".") == name.lower():
            add("N2", "MUST", "first line only restates the tool name")

    schema = _field(tool, "input_schema", "inputSchema") or {}
    props = schema.get("properties") or {}
    if first and len(desc.splitlines()) == 1 and len(props) > 2:
        add(
            "N3",
            "SHOULD",
            f"one-line description for a tool with {len(props)} arguments",
        )

    # S1: input schema
    if schema.get("type") != "object":
        add("S1", "MUST", "inputSchema is not a JSON object schema")
    for pname, pschema in props.items():
        if not (pschema.get("description") or "").strip():
            add("S1", "MUST", f"argument '{pname}' has no description")
        if SECRET_PARAM_RE.search(pname):
            add("U3", "MUST", f"argument '{pname}' looks like a credential (heuristic)")
        if pname.lower() in IDENTITY_PARAMS:
            add(
                "U6",
                "MUST",
                f"argument '{pname}' selects an identity; derive it from the token (heuristic)",
            )
        if pname.lower() in PRIVILEGE_PARAMS:
            add(
                "U6",
                "MUST",
                f"argument '{pname}' asserts a privilege or the acting user; "
                "gate a separate tool with required_permission instead (heuristic)",
            )

    # O1: output schema
    out_schema = _field(tool, "output_schema", "outputSchema")
    if not out_schema:
        add("O1", "MUST", "no outputSchema")
    elif out_schema.get("type") != "object":
        add("O1", "MUST", "outputSchema is not a JSON object schema")

    # A1/A2: annotations
    ann = getattr(tool, "annotations", None)
    ann_d = ann.model_dump(by_alias=True, exclude_none=True) if ann is not None else {}
    if "readOnlyHint" not in ann_d:
        add("A1", "MUST", "readOnlyHint is not set")
    elif ann_d["readOnlyHint"] is False:
        missing = [h for h in WRITE_HINTS if h not in ann_d]
        if missing:
            add("A2", "SHOULD", f"write tool does not set {', '.join(missing)}")
    elif ann_d["readOnlyHint"] is True and (
        "destructiveHint" in ann_d or "idempotentHint" in ann_d
    ):
        add("A1", "SHOULD", "destructive/idempotent hint set on a read-only tool")

    # B1: listings need a bound
    bare = _strip_prefix(name, prefix)
    if bare.startswith(LISTING_VERBS):
        limit_names = [p for p in props if p in LIMIT_PARAMS]
        if not limit_names:
            add(
                "B1",
                "MUST",
                "listing/search tool has no limit-like argument (heuristic)",
            )
        else:
            for p in limit_names:
                if (
                    props[p].get("type") in ("integer", "number")
                    and "maximum" not in props[p]
                ):
                    add("B1", "SHOULD", f"argument '{p}' has no maximum in the schema")
    return out


def _result_text(result: Any) -> str:
    """Join the text blocks of a call result."""
    return "\n".join(
        getattr(block, "text", "")
        for block in (result.content or [])
        if getattr(block, "text", None)
    )


def audit_surface(tools: list[Any]) -> list[Finding]:
    """Check properties of the whole tool list (N4)."""
    if len(tools) > MAX_TOOLS:
        return [
            Finding(
                "N4",
                "SHOULD",
                "(server)",
                f"{len(tools)} tools (more than {MAX_TOOLS}); say why or offer a smaller default set",
            )
        ]
    return []


def _record_widths(value: Any) -> list[int]:
    """Return the field count of the payload and of each dict inside its lists."""
    if not isinstance(value, dict):
        return []
    widths = [len(value)]
    for field in value.values():
        if isinstance(field, list):
            widths += [len(item) for item in field if isinstance(item, dict)]
    return widths


def audit_call(
    tool: Any, result: Any, *, expect_error: bool, max_bytes: int
) -> list[Finding]:
    """Check the result of one real call (E1, E2, O1, O2, O3, U3, B1)."""
    out: list[Finding] = []
    name = tool.name
    text = _result_text(result)
    structured_json = json.dumps(result.structured_content or {})
    size = len(text.encode()) + len(structured_json.encode())

    if size > max_bytes:
        out.append(
            Finding("B1", "MUST", name, f"result is {size} bytes (limit {max_bytes})")
        )
    if CREDENTIAL_RE.search(text) or CREDENTIAL_RE.search(structured_json):
        out.append(Finding("U3", "MUST", name, "result contains a PEM block or a JWT"))
    if expect_error:
        if not result.is_error:
            out.append(Finding("E1", "MUST", name, "failing input did not set isError"))
        elif not text.strip():
            out.append(Finding("E2", "MUST", name, "error result has no text"))
        elif re.search(r"Traceback \(most recent call last\)|goroutine \d+ \[", text):
            out.append(Finding("E2", "MUST", name, "error text contains a stack trace"))
        return out
    if result.is_error:
        out.append(
            Finding("E1", "SHOULD", name, f"call returned isError: {text[:120]!r}")
        )
        return out
    out_schema = _field(tool, "output_schema", "outputSchema")
    if out_schema:
        if result.structured_content is None:
            out.append(
                Finding(
                    "O1", "MUST", name, "outputSchema declared but no structuredContent"
                )
            )
        else:
            try:
                jsonschema.validate(result.structured_content, out_schema)
            except jsonschema.ValidationError as exc:
                out.append(
                    Finding(
                        "O1", "MUST", name, f"structuredContent invalid: {exc.message}"
                    )
                )
    if result.structured_content is not None and not text.strip():
        out.append(
            Finding(
                "O2", "SHOULD", name, "structuredContent has no text block alongside it"
            )
        )
    widest = max(_record_widths(result.structured_content), default=0)
    if widest > MAX_RECORD_FIELDS:
        out.append(
            Finding(
                "O3",
                "SHOULD",
                name,
                f"a record has {widest} fields (more than {MAX_RECORD_FIELDS}); curate the fields",
            )
        )
    return out


def _bare_tools_list_status(url: str, bearer: str | None) -> int:
    """POST a tools/list with no initialize and no session id; return the HTTP status."""
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    ).encode()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return exc.code


def check_401(url: str) -> list[Finding]:
    """POST a bare tools/list with an invalid bearer; expect HTTP 401 (X2)."""
    status = _bare_tools_list_status(url, "invalid-audit-token")
    if status != 401:
        return [
            Finding(
                "X2",
                "MUST",
                "(transport)",
                f"bad bearer got HTTP {status}, expected 401",
            )
        ]
    return []


def check_stateless(url: str, bearer: str | None) -> list[Finding]:
    """POST a bare tools/list with no session; a stateless server answers 200 (X1)."""
    status = _bare_tools_list_status(url, bearer)
    if status != 200:
        return [
            Finding(
                "X1",
                "MUST",
                "(transport)",
                f"tools/list without initialize or a session id got HTTP {status}, "
                "expected 200 (serve stateless HTTP)",
            )
        ]
    return []


def check_legacy_sse(url: str, bearer: str | None) -> list[Finding]:
    """Detect an endpoint that speaks only the deprecated HTTP+SSE transport (X1).

    The spec's backwards-compatibility procedure: a POST ``initialize`` that gets
    a 4xx, then a GET that answers ``text/event-stream`` opening with an
    ``endpoint`` event, identifies the 2024-11-05 transport. A streamable HTTP
    server answers the POST, so it is never flagged. A 401 or 403 is not
    evidence either way.
    """
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "af-mcp-audit", "version": "0"},
            },
        }
    ).encode()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    post = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(post, timeout=15):
            return []
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return []
    except OSError:
        return []

    get_headers = {**headers, "Accept": "text/event-stream"}
    get = urllib.request.Request(url, method="GET", headers=get_headers)
    try:
        with urllib.request.urlopen(get, timeout=LEGACY_PROBE_TIMEOUT) as resp:
            if "text/event-stream" not in resp.headers.get("Content-Type", ""):
                return []
            # The stream never ends, so read only its first few lines.
            for _ in range(LEGACY_PROBE_LINES):
                if (
                    resp.readline().decode(errors="replace").strip()
                    == "event: endpoint"
                ):
                    return [
                        Finding(
                            "X1",
                            "MUST",
                            "(transport)",
                            "endpoint speaks only the deprecated HTTP+SSE transport "
                            "(an SSE stream that opens with an 'endpoint' event); "
                            "serve streamable HTTP and set 'transport: http' in services.yaml",
                        )
                    ]
    except (OSError, TimeoutError):
        return []
    return []


def render(findings: list[Finding], n_tools: int) -> str:
    """Render the findings table in the skill's output format."""
    lines = [f"Audited {n_tools} tools.", ""]
    if not findings:
        return "\n".join([*lines, "No findings."])
    lines += ["| Item | Level | Tool | Finding |", "|------|-------|------|---------|"]
    order = {"MUST": 0, "SHOULD": 1}
    for f in sorted(findings, key=lambda f: (order[f.level], f.item, f.tool)):
        lines.append(f"| {f.item} | {f.level} | `{f.tool}` | {f.message} |")
    must = sum(f.level == "MUST" for f in findings)
    lines += ["", f"{must} MUST, {len(findings) - must} SHOULD."]
    return "\n".join(lines)


def _transport(args: argparse.Namespace) -> Any:
    """Build the client transport from the CLI arguments."""
    if args.stdio:
        parts = shlex.split(args.stdio)
        return StdioTransport(command=parts[0], args=parts[1:])
    return args.url


async def run(args: argparse.Namespace) -> tuple[int, list[Finding]]:
    """Connect, list tools, audit, and optionally call one tool."""
    token = os.environ.get(args.token_env)
    auth = token if (args.url and token) else None
    findings: list[Finding] = []
    if args.url:
        findings += check_legacy_sse(args.url, token)
        if findings:
            # A legacy SSE endpoint cannot be audited over streamable HTTP.
            return 0, findings
    async with Client(_transport(args), auth=auth) as client:
        tools = await client.list_tools()
        for tool in tools:
            findings += audit_tool(tool, args.prefix)
        findings += audit_surface(list(tools))
        if args.call:
            by_name = {t.name: t for t in tools}
            if args.call not in by_name:
                sys.stderr.write(f"--call: no tool named {args.call!r}\n")
                sys.exit(EXIT_ERROR)
            result = await client.call_tool(
                args.call, json.loads(args.args_json), raise_on_error=False
            )
            findings += audit_call(
                by_name[args.call],
                result,
                expect_error=args.expect_error,
                max_bytes=args.max_bytes,
            )
    if args.check_401 and args.url:
        findings += check_401(args.url)
    if args.check_stateless and args.url:
        findings += check_stateless(args.url, token)
    return len(tools), findings


def main() -> None:
    """CLI entry point."""
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--url", help="streamable HTTP endpoint, e.g. http://localhost:8000/mcp"
    )
    target.add_argument("--stdio", help="command that starts a stdio server")
    p.add_argument("--prefix", help="service prefix every tool name must carry (N1/P1)")
    p.add_argument(
        "--token-env",
        default="MCP_BEARER_TOKEN",
        help="environment variable holding a bearer token (never pass a token as an argument)",
    )
    p.add_argument("--call", help="also call this tool once")
    p.add_argument("--args-json", default="{}", help="JSON arguments for --call")
    p.add_argument(
        "--expect-error", action="store_true", help="the --call input must fail"
    )
    p.add_argument(
        "--max-bytes", type=int, default=50_000, help="result size ceiling for --call"
    )
    p.add_argument(
        "--check-401",
        action="store_true",
        help="check a bad bearer gets HTTP 401 (needs --url)",
    )
    p.add_argument(
        "--check-stateless",
        action="store_true",
        help="check a bare tools/list works with no session (needs --url)",
    )
    args = p.parse_args()

    try:
        n_tools, findings = asyncio.run(run(args))
    except Exception as exc:  # noqa: BLE001 - any connection failure means no audit
        sys.stderr.write(f"audit could not run: {type(exc).__name__}: {exc}\n")
        sys.exit(EXIT_ERROR)
    print(render(findings, n_tools))
    sys.exit(1 if any(f.level == "MUST" for f in findings) else 0)


if __name__ == "__main__":
    main()
