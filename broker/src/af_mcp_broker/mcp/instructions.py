"""Compose the aggregator's model-facing instructions (dual enforcement, re-review finding 6).

Enforcement on this platform is dual: a *technical* gate (the group-derived
permission check in the authorization middleware, which denies unauthorized
calls outright and remains authoritative) AND a *model-facing* policy layer --
guidance the LLM agent itself reads and reasons over. This module builds that
second layer: a platform preamble, the gateway's own ``agent_policy``
(service_registry.py's ``ServiceSpec.agent_policy``), and a pointer to
af_list_mcp_servers, which serves every other service's policy (issue #651).
The result is passed as FastMCP's ``instructions`` on the aggregator (see
mcp/aggregator.py's ``build_aggregator``), which surface
it to clients in the MCP ``initialize`` response.

The model-facing layer is guidance, NOT an access-control boundary -- a
capable-but-adversarial model can ignore it. The technical gate is what
actually stops an unauthorized call; the instructions exist so a *cooperative*
agent behaves well (does not retry a denial, routes the user to link an
identity, confirms before mutating real facility state).

Kept a pure function of the registry so it is unit-testable without building a
whole server.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from af_mcp_broker.service_registry import LIST_MCP_SERVERS_TOOL_NAME

if TYPE_CHECKING:
    from af_mcp_broker.credmon.guidance import JobCredentialGuide
    from af_mcp_broker.service_registry import ServiceRegistry

# The platform preamble: guidance that applies to every call through the
# gateway, independent of which service is targeted. The deny-is-policy and
# missing-credential-is-policy paragraphs are the actual conceptual deliverable
# of re-review finding 6 -- they tell a cooperative agent how to interpret the two
# failure modes the technical gate produces.
_PLATFORM_PREAMBLE = """\
You are connected to the AF MCP gateway: a credential-brokering Model Context \
Protocol gateway that fronts many backend services (data management, metadata, \
filesystem, compute, documentation) behind a single endpoint. Each service's \
tools are namespaced by a service prefix (for example rucio_, fs_, jlab_).

Access to each service is authorization-gated by the caller's group-derived \
permissions, and some services additionally require the caller to have a \
linked identity or credential. Two failure modes are policy decisions, not \
transient errors -- do not retry them:

- A denial (the caller lacks the required permission) means the user is not \
authorized for that service. Tell them they lack access and pass on any \
groups the error names as granting it; do not retry the call.
- A missing-credential or not-linked failure means the user must link an \
identity first. Route them to the af_link_identity tool or the portal; do not \
retry the call.

Services also declare a trust tier: user-tier services act only with the \
caller's own per-user credentials, while service-tier and infrastructure-tier \
services touch shared facility infrastructure and warrant more caution."""

# Clients truncate long instructions (Claude Code keeps the first 4096
# characters by default, issues #526 and #651), and the services' policies
# together exceed that, so the instructions only point at them.
_SERVICE_POLICY_POINTER = f"""\
A service may declare an agent_policy: guidance you must respect when deciding \
whether and how to call its tools -- in particular, which operations are safe \
reads and which change real facility state and should be confirmed with the \
user first. The user's explicit allowance for the current task, naming the \
service or the whole gateway, is that confirmation; a request that only \
implies the action is not. Before your first call to a service's tools, call \
{LIST_MCP_SERVERS_TOOL_NAME} and follow the agent_policy in that service's \
entry."""


def compose_agent_instructions(
    registry: ServiceRegistry, job_credentials: JobCredentialGuide | None = None
) -> str:
    """Compose the aggregator's model-facing instructions from *registry*.

    Returns the platform preamble, the gateway service's own
    ``agent_policy``, and -- when any other service declares one -- a
    paragraph telling the agent to read that service's policy from
    af_list_mcp_servers before its first call, followed by the names of the
    services that declare one. Pure function of the registry.

    *job_credentials*, given only when the HTCondor credmon integration is
    enabled, adds its kind-agnostic section on using linked credentials in
    jobs (credmon/guidance.py) right after the preamble -- omitted when no
    kind is wired, so sites without HTCondor never see it.
    """
    sections = [_PLATFORM_PREAMBLE]
    # Clients truncate long instructions from the end (Claude Code keeps the
    # first 4096 characters by default, issue #526), so the platform-wide
    # sections come first and the list of service names, the only part that
    # grows with the registry, comes last.
    if job_credentials is not None and job_credentials.kinds:
        sections.append(job_credentials.instructions())
    services = registry.all_services()
    sections.extend(
        f"{spec.name}: {spec.agent_policy}"
        for spec in services
        if spec.builtin and spec.agent_policy is not None
    )
    with_policy = [
        spec.name
        for spec in services
        if not spec.builtin and spec.agent_policy is not None
    ]
    if with_policy:
        sections.append(
            _SERVICE_POLICY_POINTER
            + "\n\nServices with an agent_policy: "
            + ", ".join(with_policy)
            + "."
        )
    return "\n\n".join(sections)
