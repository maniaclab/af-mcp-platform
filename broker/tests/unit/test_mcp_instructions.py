from __future__ import annotations

from typing import Any

from af_mcp_broker.credmon.guidance import JobCredentialGuide
from af_mcp_broker.mcp.instructions import compose_agent_instructions
from af_mcp_broker.service_registry import ServiceRegistry, ServiceSpec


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


def test_compose_includes_a_services_agent_policy() -> None:
    registry = ServiceRegistry()
    registry.register(
        _spec(name="widgets", prefix="widgets", agent_policy="Widgets are read-only.")
    )
    text = compose_agent_instructions(registry)
    assert "widgets" in text
    assert "Widgets are read-only." in text


def test_compose_omits_services_without_agent_policy() -> None:
    registry = ServiceRegistry()
    registry.register(_spec(name="withpolicy", prefix="wp", agent_policy="Say hi."))
    registry.register(_spec(name="nopolicy", prefix="np", agent_policy=None))
    text = compose_agent_instructions(registry)
    assert "Say hi." in text
    # A service with no agent_policy contributes no per-service policy line.
    assert "nopolicy" not in text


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
# Headroom for the platform-wide sections to grow before they reach the limit.
_PLATFORM_WIDE_MARGIN = 1024


def _registry_with_long_policies() -> ServiceRegistry:
    registry = ServiceRegistry()
    for i in range(20):
        registry.register(
            _spec(name=f"svc{i}", prefix=f"svc{i}", agent_policy="Be careful. " * 40)
        )
    return registry


def _all_kinds_guide() -> JobCredentialGuide:
    return JobCredentialGuide(
        service_prefix="af_", kinds=frozenset({"x509", "krb5", "servicex"})
    )


def test_job_credential_section_precedes_per_service_policies() -> None:
    """Clients truncate long instructions from the end (issue #526), so the
    platform-wide job-credential section comes before the per-service
    policies, which are the longest and least critical part."""
    guide = _all_kinds_guide()

    text = compose_agent_instructions(_registry_with_long_policies(), guide)

    assert text.index(guide.instructions()) < text.index("Per-service policies:")


def test_platform_wide_sections_fit_claude_codes_instruction_limit() -> None:
    """Everything before the per-service policies survives Claude Code's
    truncation, with room to grow, however many services a site registers."""
    guide = _all_kinds_guide()
    text = compose_agent_instructions(_registry_with_long_policies(), guide)

    platform_wide = text[: text.index("Per-service policies:")]

    assert guide.instructions() in platform_wide
    assert len(platform_wide) <= _CLAUDE_CODE_INSTRUCTIONS_LIMIT - _PLATFORM_WIDE_MARGIN
