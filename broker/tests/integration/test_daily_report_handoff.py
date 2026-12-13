"""The daily report's agent hand-off prompt names only tools and parameters the gateway really serves.

The prompt is built from ``service_registry``'s tool-name constants, so a
renamed tool renames itself there; this test catches the rest of the drift:
a tool removed from the builtin service, or a parameter of
``af_admin_tool_outcomes`` the prompt names that its signature no longer has.
It reads the tools off a real ``build_aggregator`` with the feedback inbox
on (so the ``af_*_feedback`` tools are registered too), over the session's
ephemeral Postgres.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from broker_state_helpers import aggregator_inputs
from cryptography.fernet import Fernet
from pydantic import SecretStr

from af_mcp_broker.authorization import EntitlementPolicy
from af_mcp_broker.config import Settings
from af_mcp_broker.credentials import CredentialRegistry
from af_mcp_broker.feedback import FeedbackService
from af_mcp_broker.feedback.store import PostgresFeedbackStore
from af_mcp_broker.mcp.aggregator import build_aggregator
from af_mcp_broker.reports.daily import handoff_prompt
from af_mcp_broker.service_registry import (
    ADMIN_TOOL_OUTCOMES_TOOL_NAME,
    RESERVED_PREFIX,
    ServiceRegistry,
)
from af_mcp_broker.shared_state import InMemorySharedState
from af_mcp_broker.usage import InMemoryUsageStore
from af_mcp_broker.usage.store import OUTCOME_GROUP_BYS

if TYPE_CHECKING:
    import asyncpg

_SINCE = datetime(2026, 12, 12, 15, 0, tzinfo=UTC)
_UNTIL = datetime(2026, 12, 13, 15, 0, tzinfo=UTC)


async def _builtin_tool_parameters(pool: asyncpg.Pool) -> dict[str, dict[str, Any]]:
    """Each af_* tool a gateway with the feedback inbox registers, with its input schema's properties."""
    store = PostgresFeedbackStore(pool)
    await store.start()
    policy = EntitlementPolicy(group_permissions={"__authenticated__": []})
    feedback = FeedbackService(
        store,
        policy,
        InMemorySharedState(),
        broker_version="9.9.9",
        service_names=frozenset({"gateway_service"}),
        submit_interval_seconds=600,
        usage_store=InMemoryUsageStore(),
    )
    settings = Settings(broker_state_key=SecretStr(Fernet.generate_key().decode()))
    mcp = build_aggregator(
        ServiceRegistry(),
        settings,
        policy,
        CredentialRegistry(),
        **aggregator_inputs(),
        feedback=feedback,
    )
    return {
        tool.name: tool.parameters.get("properties", {})
        for tool in await mcp.local_provider.list_tools()
        if tool.name.startswith(f"{RESERVED_PREFIX}_")
    }


async def test_every_tool_the_prompt_names_is_a_registered_builtin_tool(
    postgres_pool: asyncpg.Pool,
) -> None:
    tools = await _builtin_tool_parameters(postgres_pool)
    named = set(
        re.findall(rf"\b{RESERVED_PREFIX}_[a-z_]+\b", handoff_prompt(_SINCE, _UNTIL))
    )

    assert ADMIN_TOOL_OUTCOMES_TOOL_NAME in named
    assert named <= set(tools)


async def test_every_parameter_the_prompt_names_is_on_the_outcomes_tool(
    postgres_pool: asyncpg.Pool,
) -> None:
    tools = await _builtin_tool_parameters(postgres_pool)
    prompt = handoff_prompt(_SINCE, _UNTIL)
    # name=value pairs: every parameter the prompt passes a value to.
    passed = re.findall(r"\b([a-z_]+)=(\S+?)(?=[\s,.]|$)", prompt)

    names = {name for name, _ in passed}
    assert {"since", "until", "group_by"} <= names
    assert names <= set(tools[ADMIN_TOOL_OUTCOMES_TOOL_NAME])
    assert {value for name, value in passed if name == "group_by"} <= set(
        OUTCOME_GROUP_BYS
    )
