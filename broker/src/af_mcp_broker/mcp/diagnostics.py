from __future__ import annotations

import contextlib
import re
from datetime import (
    datetime,  # noqa: TC003 -- FastMCP resolves the tool parameter annotations at runtime
)
from typing import TYPE_CHECKING, Annotated, Any

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_context
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

from af_mcp_broker.authorization import get_action_type, get_principal_permissions
from af_mcp_broker.authorization.rate_limit import (
    RATE_LIMIT_MAX_TOOLS,
    RateLimitStatus,
    covered_tool_names,
    rate_limit_statuses,
    read_rate_limit_usage,
)
from af_mcp_broker.service_registry import (
    ADMIN_TOOL_OUTCOMES_TOOL_NAME,
    LINK_IDENTITY_TOOL_NAME,
    LIST_IDENTITIES_TOOL_NAME,
    LIST_MCP_SERVERS_TOOL_NAME,
    RATE_LIMITS_TOOL_NAME,
    SEARCH_TOOLS_TOOL_NAME,
    USAGE_TOOL_NAME,
    WHOAMI_TOOL_NAME,
    identity_provider_url,
)
from af_mcp_broker.service_status import (
    SESSION_REQUIRED_LINK_DETAIL,
    ExcludedTool,
    LinkState,
    ServiceStatus,
    granting_groups_for,
    service_status,
    visible_excluded_tools,
)
from af_mcp_broker.usage import MAX_USAGE_WINDOW_DAYS, UsageService, UsageWindowError
from af_mcp_broker.usage.service import (
    MAX_OUTCOMES_ERROR_LIMIT,
    OUTCOMES_DESCRIPTION,
)
from af_mcp_broker.usage.store import (
    OutcomeGroupBy,  # noqa: TC001 -- FastMCP resolves the tool parameter annotations at runtime
)
from af_mcp_broker.usage.summary import TOKEN_ESTIMATE_CAVEAT
from af_mcp_broker.usage.views import (
    UsageOutcomesResponse,  # noqa: TC001 -- FastMCP resolves the tool return annotation at runtime
    UsageResponse,  # noqa: TC001 -- FastMCP resolves the tool return annotation at runtime
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from fastmcp import FastMCP
    from fastmcp.tools.base import Tool

    from af_mcp_broker.authorization import EntitlementPolicy
    from af_mcp_broker.config import IdentityProviderConfig, Settings
    from af_mcp_broker.credentials import CredentialProvider, CredentialRegistry
    from af_mcp_broker.credmon.guidance import JobCredentialGuide
    from af_mcp_broker.principal import Principal
    from af_mcp_broker.service_registry import ServiceRegistry
    from af_mcp_broker.shared_state import SharedState
    from af_mcp_broker.usage import UsageStore

# Broker-native diagnostic tools (issue #153), registered directly on the
# aggregator's FastMCP instance -- never as a services.yaml entry -- for two
# reasons worth keeping explicit:
#
#   1. They are needed precisely when a service is broken, so a separate
#      aggregated MCP server (itself just another service) could be the very
#      thing that is down.
#   2. They describe the broker's own in-process state (identity linkage,
#      per-service availability, the caller's own permissions) rather than
#      proxying to anything, so they need no credential and no ProxyProvider
#      at all -- calling register_diagnostic_tools() below adds them as
#      ordinary local tools, never a provider.
#
# To EntitlementMiddleware/AuthorizationMiddleware these are ordinary methods
# of the builtin gateway service the ServiceRegistry always carries (issue
# #240, replacing issue #153's name-based bypass): the af prefix maps to that
# entry on the normal get_by_tool_prefix path, its "__none__" permission
# keeps them visible/callable for every authenticated caller regardless of
# entitlements, and the calls are audited/metered with service=gateway_service like
# everything else. ProxyProvider still never enters the picture -- the
# builtin spec gets no provider (aggregator.py's _register_services skips
# it), so dispatch stays local to the tools registered below.
#
# Reuses rather than reimplements: af_list_mcp_servers calls service_status.py's
# service_status() (issue #123's per-service status derivation, same
# "available"/"link_required"/"permission_required"/"unavailable"/
# "misconfigured" taxonomy and canned sentences /v1/catalog already returns),
# and both af_list_identities/af_list_mcp_servers read the identity<->service
# join (target_to_alias) issue #90 added for /v1/catalog's credential_provider
# field. No second status taxonomy, no second join.


class WhoamiResult(BaseModel):
    """The caller's own identity as the broker currently sees it -- af_whoami's return value."""

    model_config = ConfigDict(frozen=True)

    subject: str
    # The name the platform shows for the caller (DISPLAY_NAME_ATTRIBUTES);
    # the subject when the directory has none.
    display_name: str
    groups: list[str]
    permissions: list[str]
    # POSIX identity is optional (issue #148): null for a principal whose
    # account has no filesystem/grid identity, as on /v1/identities.
    unixname: str | None
    uid: int | None
    gid: int | None


class DiagnosticJobCredential(BaseModel):
    """How an HTCondor job receives and uses this identity's credential (docs/credmon.md)."""

    model_config = ConfigDict(frozen=True)

    # The credd service a job requests: use_oauth_services = <service>.
    service: str
    # Where the credential lands on the worker node.
    path: str
    # What the file holds, and the environment variable to point at it
    # (None when tools read the file directly).
    format: str | None
    env: str | None


class DiagnosticIdentityProvider(BaseModel):
    """One configured identity provider and whether the caller has linked it -- af_list_identities' per-provider row."""

    model_config = ConfigDict(frozen=True)

    id: str
    display_name: str
    enables: str
    # None when the caller's credential cannot check this link (a personal
    # access token on a provider that needs an interactive sign-in); then
    # `detail` says so and where to check it instead.
    linked: bool | None
    # True when the caller linked a credential that a backend rejected, so
    # `linked` is false but re-linking (not a first link) is the fix.
    rejected: bool = False
    # True when the caller linked a credential that has since run out with
    # nothing to renew it; re-linking is the fix here too.
    expired: bool = False
    detail: str | None = None
    # Set only when the HTCondor credmon integration serves this provider's
    # kind at this site; None everywhere else.
    job_credential: DiagnosticJobCredential | None = None


# af_list_identities/af_list_mcp_servers wrap their rows in these single-field
# models rather than returning a bare list[...] (issue #216 A.1). An MCP
# outputSchema MUST be a JSON *object* schema; FastMCP does emit one for a
# bare-list return, but only by auto-wrapping it under a synthetic ``result``
# key stamped ``x-fastmcp-wrap-result`` -- a meaningless machine name, not a
# contract a client or LLM can read. A named wrapper field (``identities`` /
# ``servers``) is the authored object schema the convention asks every tool to
# declare, and reads naturally as the tool's return value.
class ListIdentitiesResult(BaseModel):
    """The broker's configured identity providers and the caller's linkage to each -- af_list_identities' return value."""

    model_config = ConfigDict(frozen=True)

    identities: list[DiagnosticIdentityProvider]


class LinkIdentityResult(BaseModel):
    """The portal deep link for one identity provider -- af_link_identity's return value."""

    model_config = ConfigDict(frozen=True)

    id: str
    display_name: str
    url: str
    # None, with `detail` saying why, when the caller's credential cannot
    # check this link (see DiagnosticIdentityProvider.linked).
    already_linked: bool | None
    detail: str | None = None


class DiagnosticMcpServer(BaseModel):
    """One configured MCP service's tool prefix, identity, and availability -- af_list_mcp_servers' per-service row."""

    model_config = ConfigDict(frozen=True)

    name: str
    display_name: str
    prefix: str
    # The identity-provider alias that powers this service's credential (see
    # api/identities.py's identity_providers / issue #90's target_to_alias
    # join), or None for a service that needs no per-user identity at all
    # (auth_type: none).
    credential_provider: str | None
    status: ServiceStatus
    status_detail: str
    # Why a link is required (only when status is "link_required"):
    # "not_linked", "rejected" (linked, but the backend rejected the stored
    # credential), "expired" (linked, but the credential ran out with nothing
    # to renew it) or "session_required" (the caller's personal access token
    # cannot check or use the link). None for every other status.
    link_state: LinkState | None
    # The service's documentation link, for every status; None when unset.
    docs_url: str | None
    # The groups whose membership grants the missing permission -- set only
    # when status is "permission_required" (same field as CatalogServer, see
    # api/permissions.py). Relay them to the user instead of only saying
    # "contact an administrator".
    granting_groups: list[str]
    # Tools the gateway deliberately turns off for this service, each with
    # the operator's reason and what to use instead. Empty for a service the
    # caller holds no permission of (see visible_excluded_tools).
    excluded_tools: list[ExcludedTool]
    # The service's agent_policy from services.yaml, or None when unset. The
    # server instructions name these services but carry only the gateway's
    # own policy (issue #651): clients truncate long instructions.
    agent_policy: str | None


class ListMcpServersResult(BaseModel):
    """The broker's configured MCP services and each one's identity/availability -- af_list_mcp_servers' return value. Wraps the rows in a named field for the same reason as ListIdentitiesResult (issue #216 A.1)."""

    model_config = ConfigDict(frozen=True)

    servers: list[DiagnosticMcpServer]


# Longest summary af_search_tools returns per hit (docs/mcp-design.md N2 keeps
# a description's first line to about 120 characters).
_SUMMARY_MAX_CHARS = 120
# Most hits one af_search_tools call returns (docs/mcp-design.md B1).
_SEARCH_MAX_LIMIT = 50
_WORD = re.compile(r"[a-z0-9]+")


class ToolSearchHit(BaseModel):
    """One entitled tool matching an af_search_tools query."""

    model_config = ConfigDict(frozen=True)

    name: str
    # First line of the tool's description; empty for an excluded tool.
    summary: str
    # The registry service the tool belongs to (as af_list_mcp_servers names it).
    service: str
    # The tool's MCP annotations as declared (readOnlyHint, ...), or None.
    annotations: dict[str, Any] | None
    # True when the gateway deliberately turns this tool off: it cannot be
    # called, and excluded_reason says why and what to use instead.
    excluded: bool = False
    excluded_reason: str | None = None


class SearchToolsResult(BaseModel):
    """The caller's entitled tools matching a query, best first -- af_search_tools' return value."""

    model_config = ConfigDict(frozen=True)

    query: str
    # Matches before `limit` was applied.
    total: int
    tools: list[ToolSearchHit]
    # Set when there is a next step: nothing matched, or the list was truncated.
    note: str | None = None


class ToolRateLimitStatus(RateLimitStatus):
    """One rate-limit rule, the caller's usage of it, and the caller's tools it covers -- af_rate_limits' per-rule row."""

    # Entitled tools the rule covers, sorted by name and capped at
    # RATE_LIMIT_MAX_TOOLS; tool_count is the uncapped number.
    tools: list[str]
    tool_count: int


class RateLimitsResult(BaseModel):
    """The tool rate limits that apply to the caller and their usage -- af_rate_limits' return value."""

    model_config = ConfigDict(frozen=True)

    # One line saying where the caller stands, so a client can relay it as is.
    summary: str
    rules: list[ToolRateLimitStatus]
    # False when usage could not be read: rules and tools are still listed.
    usage_available: bool
    # Set when there is a next step: no rules, or usage unavailable.
    note: str | None = None


def _rate_limits_summary(rules: Sequence[ToolRateLimitStatus]) -> str:
    if not rules:
        return "No rate limits are configured."
    plural = "s" if len(rules) != 1 else ""
    exhausted = [r for r in rules if r.used is not None and r.used >= r.limit]
    if exhausted:
        waits = ", ".join(
            f"{r.tool or r.action_type} resets in {r.resets_in_seconds}s"
            for r in exhausted
        )
        return f"{len(rules)} rate limit{plural}; at the limit: {waits}."
    return f"{len(rules)} rate limit{plural} apply; none is at its limit."


def _words(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def _summary(tool: Tool) -> str:
    lines = (tool.description or "").strip().splitlines()
    first = lines[0].strip() if lines else ""
    return first[:_SUMMARY_MAX_CHARS]


def _match_rank(name: str, other: str, query: str, tokens: list[str]) -> int | None:
    """Rank one tool against a query, 0 (best) to 2, or ``None`` when it does not match.

    A tool matches when every query token is a prefix of some word of its
    *name* or of *other* (a callable tool's description, title and tags; an
    excluded tool's reason). Rank 0 is an exact name match (the whole query
    equals the tool name); rank 1 means every query token matched a word of
    the name; rank 2 means at least one token needed *other*.
    """
    if name.lower() == query:
        return 0
    name_words = _words(name)
    other_words = _words(other)
    in_name = [any(w.startswith(t) for w in name_words) for t in tokens]
    in_other = [any(w.startswith(t) for w in other_words) for t in tokens]
    if not all(n or o for n, o in zip(in_name, in_other, strict=True)):
        return None
    return 1 if all(in_name) else 2


def _search_entitled_tools(
    tools: Sequence[Tool],
    excluded: Sequence[tuple[str, ExcludedTool]],
    registry: ServiceRegistry,
    query: str,
) -> list[ToolSearchHit]:
    """Rank *tools* and the *excluded* (service name, tool) pairs, both already limited to the caller's entitlements, against *query*, best first, ties broken by name."""
    query = query.strip().lower()
    tokens = _words(query)
    ranked: list[tuple[int, str, ToolSearchHit]] = []
    for tool in tools:
        rank = _match_rank(
            tool.name,
            " ".join([tool.description or "", tool.title or "", *sorted(tool.tags)]),
            query,
            tokens,
        )
        if rank is None:
            continue
        service = registry.get_by_tool_prefix(tool.name)
        hit = ToolSearchHit(
            name=tool.name,
            summary=_summary(tool),
            service=service.name if service is not None else "",
            annotations=tool.annotations.model_dump(by_alias=True, exclude_none=True)
            if tool.annotations is not None
            else None,
        )
        ranked.append((rank, tool.name, hit))
    for service_name, excluded_tool in excluded:
        rank = _match_rank(excluded_tool.name, excluded_tool.reason, query, tokens)
        if rank is None:
            continue
        hit = ToolSearchHit(
            name=excluded_tool.name,
            summary="",
            service=service_name,
            annotations=None,
            excluded=True,
            excluded_reason=excluded_tool.reason,
        )
        ranked.append((rank, excluded_tool.name, hit))
    ranked.sort(key=lambda item: item[:2])
    return [hit for _, _, hit in ranked]


async def _require_principal() -> Principal:
    """Fetch the calling Principal that IdentityMiddleware stamped onto request-scoped state, or fail closed.

    Mirrors the identical defensive check in aggregator.py's _bearer_factory
    and entitlement_mw.py/authorization_mw.py: IdentityMiddleware runs
    outermost and always sets this before any tool body runs, so a missing
    principal here means something upstream is broken, not a caller error.
    """
    ctx = get_context()
    principal = await ctx.get_state("principal")
    if principal is None:
        raise ToolError("No authenticated principal available for this tool call")
    return principal


async def _link_view(
    provider: CredentialProvider, principal: Principal
) -> tuple[bool | None, str | None]:
    """Return ``(linked, detail)`` for *principal*'s link to *provider*: ``(None, why)`` when *principal*'s credential cannot check it, so a PAT caller is never told "not linked" (issue #601)."""
    if provider.requires_interactive_session(principal):
        return None, SESSION_REQUIRED_LINK_DETAIL
    return await provider.is_linked(principal), None


def register_diagnostic_tools(
    mcp: FastMCP,
    registry: ServiceRegistry,
    policy: EntitlementPolicy,
    credential_registry: CredentialRegistry,
    identity_providers: dict[str, CredentialProvider],
    identity_provider_configs: dict[str, IdentityProviderConfig],
    target_to_alias: dict[str, str],
    settings: Settings,
    shared_state: SharedState,
    usage_store: UsageStore,
    job_credentials: JobCredentialGuide | None = None,
) -> None:
    """(Re)register the af_* diagnostic tools on *mcp*, bound to the given state.

    Called from aggregator.py's build_aggregator(). Any previous registration
    of the same tool names is removed first so this is safe to call again on
    the same *mcp* without FastMCP logging a duplicate-tool warning.
    """
    # The same rules GET /v1/usage applies, over the same store and policy.
    usage = UsageService(usage_store, policy)

    for name in (
        WHOAMI_TOOL_NAME,
        LIST_IDENTITIES_TOOL_NAME,
        LIST_MCP_SERVERS_TOOL_NAME,
        LINK_IDENTITY_TOOL_NAME,
        USAGE_TOOL_NAME,
        ADMIN_TOOL_OUTCOMES_TOOL_NAME,
        SEARCH_TOOLS_TOOL_NAME,
        RATE_LIMITS_TOOL_NAME,
    ):
        with contextlib.suppress(KeyError):
            mcp.local_provider.remove_tool(name)

    @mcp.tool(
        name=WHOAMI_TOOL_NAME,
        annotations=ToolAnnotations(
            title="Who am I",
            read_only_hint=True,
            open_world_hint=False,
        ),
    )
    async def _whoami() -> WhoamiResult:
        """Return the caller's own subject, display name, POSIX identity, groups, and effective permissions.

        ``unixname`` is the caller's username at the facility: the account
        user-tier backends act as (filesystem access, notebook ownership,
        HTCondor job owner). ``uid``/``gid`` are its numeric ids, useful when
        a filesystem permission is denied. All three are null when the
        caller's account has no POSIX identity.

        Call this when a tool call fails with a permission/permission error
        (e.g. "requires permission '...'") to see exactly which groups and
        permissions the caller currently holds, so you can tell them
        whether the fix is a missing group membership or something else.
        Needs no permission of its own and never contacts a service, so it
        always answers even when every other service is down.
        """
        principal = await _require_principal()
        caps = get_principal_permissions(principal, policy)
        return WhoamiResult(
            subject=principal.subject,
            display_name=principal.display_name or principal.subject,
            groups=sorted(principal.groups),
            permissions=sorted(caps),
            unixname=principal.unixname,
            uid=principal.uid,
            gid=principal.gid,
        )

    @mcp.tool(
        name=LIST_IDENTITIES_TOOL_NAME,
        annotations=ToolAnnotations(
            title="List identity providers",
            read_only_hint=True,
            open_world_hint=False,
        ),
    )
    async def _list_identities() -> ListIdentitiesResult:
        """List the broker's configured identity providers and whether the caller has linked each one.

        Call this when a tool call fails with a "not linked" error, or when
        a service's tools are missing or non-functional and you need to
        find out which identity provider it depends on and whether this
        caller has connected it yet (link it from the portal's Identities
        page). `linked: null` means the link cannot be checked with the
        caller's personal access token; relay `detail` to the user instead
        of telling them to link. Needs no permission of its own and never
        contacts a service.
        """
        principal = await _require_principal()
        providers: list[DiagnosticIdentityProvider] = []
        for alias, provider in identity_providers.items():
            cfg = identity_provider_configs[alias]
            job_cred = (
                job_credentials.for_provider_type(cfg.type)
                if job_credentials is not None
                else None
            )
            linked, detail = await _link_view(provider, principal)
            rejected = provider.tracks_rejection and await provider.is_rejected(
                principal
            )
            providers.append(
                DiagnosticIdentityProvider(
                    id=alias,
                    display_name=cfg.display_name,
                    enables=cfg.enables,
                    linked=linked,
                    rejected=rejected,
                    expired=linked is False
                    and not rejected
                    and await provider.is_expired(principal),
                    detail=detail,
                    job_credential=DiagnosticJobCredential(
                        service=job_cred.service,
                        path=job_cred.path,
                        format=job_cred.format,
                        env=job_cred.env,
                    )
                    if job_cred is not None
                    else None,
                )
            )
        return ListIdentitiesResult(identities=providers)

    @mcp.tool(
        name=LINK_IDENTITY_TOOL_NAME,
        annotations=ToolAnnotations(
            title="Link an identity provider",
            read_only_hint=True,
            open_world_hint=False,
        ),
    )
    async def _link_identity(provider: str) -> LinkIdentityResult:
        """Return the portal URL to link (or re-link) one identity provider.

        Call this after a tool call fails with a "not linked" error, or
        after `af_list_identities` shows `linked: false` for a provider a
        service needs, to get the exact link to hand the user. `provider`
        is the identity-provider alias -- the same `id` field
        `af_list_identities` returns. Calling this for an already-linked
        provider is fine too (e.g. to get the link again so the user can
        re-link and rotate a passphrase); `already_linked` just reports the
        current state, it never blocks the call; `already_linked: null`
        means the caller's personal access token cannot check it, and
        `detail` says so.
        """
        principal = await _require_principal()
        if provider not in identity_providers:
            valid = sorted(identity_providers)
            raise ToolError(
                f"Unknown identity provider {provider!r}. Valid providers: "
                f"{valid}. Call `{LIST_IDENTITIES_TOOL_NAME}` first to see "
                "the configured providers and their aliases."
            )
        cfg = identity_provider_configs[provider]
        already_linked, detail = await _link_view(
            identity_providers[provider], principal
        )
        return LinkIdentityResult(
            id=provider,
            display_name=cfg.display_name,
            url=identity_provider_url(settings, provider),
            already_linked=already_linked,
            detail=detail,
        )

    @mcp.tool(
        name=USAGE_TOOL_NAME,
        description=(
            "Return the caller's own tool-call usage over a trailing window. "
            "The same data `GET /v1/usage` serves: window totals plus "
            "per-service, per-day and per-content-type aggregates of the "
            "caller's tool calls (and nobody else's -- the subject comes from "
            "the authenticated principal, never a parameter). Relay this "
            f"caveat to the user: {TOKEN_ESTIMATE_CAVEAT} `days` is the "
            f"trailing window in UTC calendar days (1..{MAX_USAGE_WINDOW_DAYS}, today inclusive). "
            "Needs no permission of its own and never contacts a service."
        ),
        annotations=ToolAnnotations(
            title="Usage summary",
            read_only_hint=True,
            open_world_hint=False,
        ),
    )
    async def _usage(
        days: Annotated[int, Field(ge=1, le=MAX_USAGE_WINDOW_DAYS)] = 30,
    ) -> UsageResponse:
        principal = await _require_principal()
        # No subject: af_usage reads only the caller's own usage.
        return await usage.summary(principal, None, days)

    @mcp.tool(
        name=ADMIN_TOOL_OUTCOMES_TOOL_NAME,
        description=(
            f"{OUTCOMES_DESCRIPTION} The same data GET /v1/admin/usage/outcomes "
            "serves. Use it to find which services and tools are failing, for "
            "whom, since when, and why. Never contacts a service."
        ),
        annotations=ToolAnnotations(
            title="Tool-call outcomes (admin)",
            read_only_hint=True,
            open_world_hint=False,
        ),
    )
    async def _admin_tool_outcomes(
        since: datetime | None = None,
        until: datetime | None = None,
        group_by: OutcomeGroupBy = "method",
        service: str | None = None,
        method: str | None = None,
        subject: str | None = None,
        error_limit: Annotated[int, Field(ge=1, le=MAX_OUTCOMES_ERROR_LIMIT)] = 20,
        *,
        include_error_free: bool = False,
    ) -> UsageOutcomesResponse:
        principal = await _require_principal()
        # The builtin service's per-tool map already refused a caller without
        # platform:usage:read; the service checks it again itself.
        try:
            return await usage.outcomes(
                principal,
                since=since,
                until=until,
                group_by=group_by,
                service=service,
                method=method,
                subject=subject,
                error_limit=error_limit,
                include_error_free=include_error_free,
            )
        except UsageWindowError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        name=LIST_MCP_SERVERS_TOOL_NAME,
        annotations=ToolAnnotations(
            title="List MCP servers",
            read_only_hint=True,
            open_world_hint=False,
        ),
    )
    async def _list_mcp_servers() -> ListMcpServersResult:
        """List every configured MCP service, the identity that powers it, and whether it's currently available to the caller.

        Call this first when an expected tool is missing from tools/list,
        or a tool call fails for a reason that isn't obviously a bad
        argument, to see each service's tool-name prefix, which identity
        provider (if any) it needs, and a short reason if it's unavailable
        (linking required, permission required, temporarily down, or
        misconfigured). A service whose status is "link_required" also
        carries link_state: "not_linked" (the identity was never linked),
        "rejected" (it is linked but the service rejected the stored
        credential, so re-link it) or "expired" (it was linked but the link
        ran out, so re-link it). A "permission_required" service also carries
        granting_groups (the groups whose membership grants it): pass them on
        to the user. docs_url, when set, links to where the service is
        described. excluded_tools lists the tools the gateway deliberately
        turns off for the service, each with the reason and what to use
        instead; they cannot be called. agent_policy, when set, is the
        service's guidance on using its tools (which calls are safe reads and
        which to confirm with the user first): read it before your first
        call to that service's tools, and follow it.
        Needs no permission of its own and never contacts a
        service -- the status reported is the broker's own last-known state,
        the same data the portal's Catalog page shows.
        """
        principal = await _require_principal()
        caps = get_principal_permissions(principal, policy)
        servers: list[DiagnosticMcpServer] = []
        for spec in registry.all_services():
            status, status_detail, _request_id, link_state = await service_status(
                spec,
                principal,
                caps,
                credential_registry,
                registry,
                support_contact=settings.support_contact,
            )
            granting_groups = granting_groups_for(spec, status, policy)
            servers.append(
                DiagnosticMcpServer(
                    name=spec.name,
                    display_name=spec.display_name or spec.name,
                    prefix=spec.prefix,
                    credential_provider=target_to_alias.get(spec.name),
                    status=status,
                    status_detail=status_detail,
                    link_state=link_state,
                    docs_url=spec.docs_url,
                    granting_groups=granting_groups,
                    excluded_tools=visible_excluded_tools(spec, caps),
                    agent_policy=spec.agent_policy,
                )
            )
        return ListMcpServersResult(servers=servers)

    @mcp.tool(
        name=SEARCH_TOOLS_TOOL_NAME,
        annotations=ToolAnnotations(
            title="Search tools",
            read_only_hint=True,
            open_world_hint=False,
        ),
    )
    async def _search_tools(
        query: str,
        limit: Annotated[int, Field(ge=1, le=_SEARCH_MAX_LIMIT)] = 10,
    ) -> SearchToolsResult:
        """Search the tools you can call by keyword and return the best matches.

        Call this when you need a tool but do not know its name, instead of
        reading the whole tool list. `query` is one or more words; a tool
        matches when every word is the start of a word in its name,
        description, title or tags (a prefix match, so a singular finds its
        plural). Matches are ranked: an exact tool name first, then tools whose
        name contains every query word, then tools that needed the description,
        title or tags; ties are ordered by name. `limit` caps the hits (1..50, default 10);
        `total` says how many matched. Only tools you are entitled to appear;
        a tool you lack permission for is never listed, even by exact name --
        use `af_list_mcp_servers` to see which services are unavailable and
        why. A tool the gateway deliberately turns off appears with
        `excluded` true and `excluded_reason` saying why and what to use
        instead (its reason is searched in place of a description); it
        cannot be called. Read-only: it never calls a tool and reuses the
        tool listing already cached for you instead of contacting the
        services again.
        """
        if not query.strip():
            raise ToolError(
                "query is empty. Pass one or more keywords (for example "
                "'replica' or 'job status') or a tool name; call "
                f"`{LIST_MCP_SERVERS_TOOL_NAME}` to browse services by prefix."
            )
        principal = await _require_principal()
        caps = get_principal_permissions(principal, policy)
        # Through the middleware chain, so EntitlementMiddleware filters to
        # this caller's tools and the per-(subject, service) listing cache
        # serves the backends' halves.
        entitled = await mcp.list_tools()
        excluded = [
            (spec.name, excluded_tool)
            for spec in registry.all_services()
            for excluded_tool in visible_excluded_tools(spec, caps)
        ]
        hits = _search_entitled_tools(entitled, excluded, registry, query)
        note: str | None = None
        if not hits:
            note = (
                f"No tool you can call matches {query!r}. Try fewer or "
                f"different keywords, or call `{LIST_MCP_SERVERS_TOOL_NAME}` "
                "to see each service's tool prefix and whether it is available "
                "to you."
            )
        elif len(hits) > limit:
            note = (
                f"Showing {limit} of {len(hits)} matches (limit={limit}). "
                "Narrow the query with more keywords, or raise limit "
                f"(maximum {_SEARCH_MAX_LIMIT})."
            )
        return SearchToolsResult(
            query=query, total=len(hits), tools=hits[:limit], note=note
        )

    @mcp.tool(
        name=RATE_LIMITS_TOOL_NAME,
        annotations=ToolAnnotations(
            title="Rate limits",
            read_only_hint=True,
            open_world_hint=False,
        ),
    )
    async def _rate_limits() -> RateLimitsResult:
        """Return the call limits that apply to you, the tools each covers, and how much of each window you have used.

        Call this before a large batch of state-changing calls, or after a
        "Rate limit ... exceeded" error, to see how many calls you have left
        and when the window resets, instead of retrying blindly. Each rule
        gives a selector (`action_type` and/or a tool-name glob `tool`; a call
        is covered when every selector set matches), `limit` calls per
        `window_seconds`, `used` so far and `resets_in_seconds`. Every
        matching rule applies, so the strictest one decides. `used` counts
        only your own calls, and includes calls that were refused;
        `resets_in_seconds` is null while no window is open. When the usage
        store is unreachable `used` is null and `usage_available` is false.
        `tools` lists up to 20 of your entitled tools the rule covers
        (`tool_count` is the full number). This call is itself counted by any
        rule that matches it. Needs no permission of its own and never
        contacts a service.
        """
        principal = await _require_principal()
        # Through the middleware chain, so EntitlementMiddleware filters to
        # this caller's tools, as af_search_tools does.
        entitled = await mcp.list_tools()
        entitled_actions: list[tuple[str, str]] = []
        for tool in entitled:
            service = registry.get_by_tool_prefix(tool.name)
            if service is None:
                continue
            permission = registry.required_permission_for(tool.name, service)
            entitled_actions.append(
                (
                    tool.name,
                    get_action_type(
                        service.name,
                        tool.name,
                        permission,
                        policy,
                        declared=service.tool_action_types.get(tool.name),
                    ),
                )
            )
        usage = await read_rate_limit_usage(
            policy.rate_limits, shared_state, principal.subject
        )
        rules: list[ToolRateLimitStatus] = []
        for rule, status in zip(
            policy.rate_limits,
            rate_limit_statuses(policy.rate_limits, usage),
            strict=True,
        ):
            covered = covered_tool_names(rule, entitled_actions)
            rules.append(
                ToolRateLimitStatus(
                    **status.model_dump(),
                    tools=covered[:RATE_LIMIT_MAX_TOOLS],
                    tool_count=len(covered),
                )
            )
        note: str | None = None
        if not rules:
            note = (
                "Your tool calls are not rate limited on this gateway, so "
                "there is nothing to wait for or plan around."
            )
        elif usage is None:
            note = (
                "Usage could not be read right now, so `used` is null. The "
                "limits still apply: expect a rate-limit error to say when "
                "to retry (Retry-After)."
            )
        return RateLimitsResult(
            summary=_rate_limits_summary(rules),
            rules=rules,
            usage_available=usage is not None,
            note=note,
        )
