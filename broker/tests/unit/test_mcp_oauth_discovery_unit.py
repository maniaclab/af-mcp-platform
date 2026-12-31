"""Unit tests for the area ``test_mcp_oauth_discovery.py`` covers; the integration tests live in ``integration/test_mcp_oauth_discovery.py``."""

from __future__ import annotations

import pytest
from mcp_oauth_discovery_support import (
    ISSUER,
)

from af_mcp_broker.cimd_client import is_allowed_client
from af_mcp_broker.config import Settings

CLAUDE = "https://claude.ai/oauth/claude-code-client-metadata"


def test_an_empty_allowlist_accepts_any_client() -> None:
    assert is_allowed_client("https://anything.example/meta.json", [])


def test_a_listed_client_is_accepted() -> None:
    assert is_allowed_client(CLAUDE, [CLAUDE])


@pytest.mark.parametrize(
    "client_id",
    [
        "https://claude.ai/oauth/other-client-metadata",
        f"{CLAUDE}/",
        f"{CLAUDE}?x=1",
        "https://claude.ai.example/oauth/claude-code-client-metadata",
        CLAUDE.upper(),
    ],
    ids=["other-path", "trailing-slash", "query", "lookalike-host", "case"],
)
def test_only_an_exact_match_is_accepted(client_id: str) -> None:
    assert not is_allowed_client(client_id, [CLAUDE])


def test_the_allowlist_parses_from_a_json_array(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_OAUTH_ALLOWED_CLIENT_IDS", f'["{CLAUDE}"]')

    assert Settings(oidc_issuer=ISSUER).mcp_oauth_allowed_client_ids == [CLAUDE]
