from __future__ import annotations

from typing import Any

from af_mcp_broker.constants import BUILTIN_SERVICE_NAME
from af_mcp_broker.credmon.guidance import JobCredentialGuide
from af_mcp_broker.mcp.instructions import compose_agent_instructions
from af_mcp_broker.service_registry import (
    LIST_MCP_SERVERS_TOOL_NAME,
    ServiceRegistry,
    ServiceSpec,
)


def _spec(**overrides: Any) -> ServiceSpec:
    defaults: dict[str, Any] = {
        "name": "example",
        "prefix": "example",
        "url": "http://example.invalid/mcp",
        "transport": "http",
        "required_permission": "__none__",
    }
    defaults.update(overrides)
    return ServiceSpec(**defaults)


def test_compose_includes_platform_preamble() -> None:
    """The composed instructions always carry the platform preamble, even for
    a bare registry (the builtin af-mcp service is always present)."""
    text = compose_agent_instructions(ServiceRegistry())
    assert text.strip() != ""
    # The core conceptual deliverable: a denial is a policy decision, not a
    # transient error the agent should retry.
    lowered = text.lower()
    assert "retry" in lowered
    assert "af_link_identity" in text


def test_compose_names_a_service_with_an_agent_policy_but_not_its_text() -> None:
    """issue #651: a service's policy is served by af_list_mcp_servers; the
    instructions only name the service, so they fit the client's limit."""
    registry = ServiceRegistry()
    registry.register(
        _spec(name="widgets", prefix="widgets", agent_policy="Widgets are read-only.")
    )
    text = compose_agent_instructions(registry)
    assert "widgets" in text.split("Services with an agent_policy:")[1]
    assert "Widgets are read-only." not in text


def test_compose_tells_the_agent_to_read_policies_from_af_list_mcp_servers() -> None:
    registry = ServiceRegistry()
    registry.register(_spec(name="widgets", prefix="widgets", agent_policy="Hi."))
    text = compose_agent_instructions(registry)
    pointer = text.split("Services with an agent_policy:")[0].rstrip().split("\n\n")[-1]
    assert LIST_MCP_SERVERS_TOOL_NAME in pointer
    assert "agent_policy" in pointer
    assert "first call" in pointer


def test_compose_includes_the_gateway_services_own_policy() -> None:
    """The gateway's policy applies on every deployment, so it stays in the
    instructions verbatim."""
    registry = ServiceRegistry()
    gateway = registry.get(BUILTIN_SERVICE_NAME)
    assert gateway is not None
    assert gateway.agent_policy is not None

    text = compose_agent_instructions(registry)

    assert f"{BUILTIN_SERVICE_NAME}: {gateway.agent_policy}" in text


def test_compose_omits_services_without_agent_policy() -> None:
    registry = ServiceRegistry()
    registry.register(_spec(name="withpolicy", prefix="wp", agent_policy="Say hi."))
    registry.register(_spec(name="nopolicy", prefix="np", agent_policy=None))
    text = compose_agent_instructions(registry)
    assert "withpolicy" in text
    # A service with no agent_policy is not named.
    assert "nopolicy" not in text


def test_compose_has_no_policy_pointer_when_only_the_gateway_has_a_policy() -> None:
    registry = ServiceRegistry()
    registry.register(_spec(name="nopolicy", prefix="np", agent_policy=None))
    text = compose_agent_instructions(registry)
    assert "Services with an agent_policy:" not in text


def test_compose_is_deterministic() -> None:
    registry = ServiceRegistry()
    registry.register(_spec(name="a", prefix="a", agent_policy="Policy A."))
    registry.register(_spec(name="b", prefix="b", agent_policy="Policy B."))
    assert compose_agent_instructions(registry) == compose_agent_instructions(registry)


def test_compose_adds_job_credential_section_when_credmon_is_wired() -> None:
    guide = JobCredentialGuide(service_prefix="af_", kinds=frozenset({"krb5"}))

    text = compose_agent_instructions(ServiceRegistry(), job_credentials=guide)

    assert guide.instructions() in text


def test_compose_has_no_job_credential_section_without_credmon() -> None:
    """Sites without HTCondor (or with credmon off) never mention it."""
    text = compose_agent_instructions(ServiceRegistry())

    assert "use_oauth_services" not in text
    assert "_CONDOR_CREDS" not in text


def test_compose_has_no_job_credential_section_when_no_kind_is_wired() -> None:
    guide = JobCredentialGuide(service_prefix="af_", kinds=frozenset())

    text = compose_agent_instructions(ServiceRegistry(), job_credentials=guide)

    assert "use_oauth_services" not in text


def test_preamble_tells_the_agent_to_relay_the_granting_groups_on_a_denial() -> None:
    """A denial error may name the groups that grant access (issue #395); the
    agent must pass them on, still without retrying. No access page exists."""
    text = compose_agent_instructions(ServiceRegistry())
    assert "groups" in text.split("A denial")[1].split("A missing-credential")[0]
    assert "Request access" not in text


# Claude Code truncates a server's instructions to this many characters
# (CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH overrides it; read from Claude Code
# 2.1.337's bundled source), so whatever must reach the agent comes first.
_CLAUDE_CODE_INSTRUCTIONS_LIMIT = 4096


def _registry_with_long_policies() -> ServiceRegistry:
    # 30 services with registry-style names, each with a ~500-character
    # policy: more services, and longer policies, than any deployment has.
    registry = ServiceRegistry()
    for i in range(30):
        registry.register(
            _spec(
                name=f"example{i:02d}_service",
                prefix=f"svc{i}",
                agent_policy="Be careful. " * 40,
            )
        )
    return registry


def _all_kinds_guide() -> JobCredentialGuide:
    return JobCredentialGuide(
        service_prefix="af_", kinds=frozenset({"x509", "krb5", "servicex"})
    )


def test_job_credential_section_precedes_the_service_policy_pointer() -> None:
    """Clients truncate long instructions from the end (issue #526), so the
    platform-wide job-credential section comes before the list of services
    with a policy, the only part that grows with the registry."""
    guide = _all_kinds_guide()

    text = compose_agent_instructions(_registry_with_long_policies(), guide)

    assert text.index(guide.instructions()) < text.index(
        "Services with an agent_policy:"
    )


def test_instructions_fit_claude_codes_instruction_limit() -> None:
    """issue #651: the whole text survives Claude Code's truncation however
    long each service's policy is, with every job-credential kind wired."""
    guide = _all_kinds_guide()

    text = compose_agent_instructions(_registry_with_long_policies(), guide)

    assert guide.instructions() in text
    assert "example29_service" in text
    assert len(text) <= _CLAUDE_CODE_INSTRUCTIONS_LIMIT


def test_compose_says_an_explicit_allowance_is_the_confirmation() -> None:
    registry = ServiceRegistry()
    registry.register(_spec(name="widgets", prefix="widgets", agent_policy="Hi."))
    text = compose_agent_instructions(registry)
    pointer = text.split("Services with an agent_policy:")[0].rstrip().split("\n\n")[-1]
    # Confirming first stays the default; a grant for the task replaces the
    # confirmation, and a request that merely implies the action does not.
    assert "confirmed with the user first" in pointer
    assert "explicit allowance" in pointer
    assert "only implies the action" in pointer
