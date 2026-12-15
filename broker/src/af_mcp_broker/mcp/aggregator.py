from __future__ import annotations

# Aggregator entry point — builds the FastMCP application that proxies tool
# calls to downstream MCP services after the broker has validated identity,
# applied entitlement filtering, checked authorization, and (for
# auth_type="bearer" services) minted and injected a per-user credential.
#
# app.py's lifespan builds the aggregator once SERVICES_FILE/POLICY_FILE/the
# credential subsystem have been loaded. The client_factory below deliberately
# never forwards the caller's inbound Authorization header to a service; see
# its docstring.
import asyncio
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple

import structlog
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_context
from fastmcp.server.providers.proxy import (
    ClientFactoryT,
    ProxyProvider,
    ProxyTool,
)
from mcp.types import Tool as McpTool
from starlette.middleware import Middleware

from af_mcp_broker import metrics
from af_mcp_broker.authorization import check_entitlement, get_principal_permissions
from af_mcp_broker.backend_client import (
    bearer_injection,
    build_client,
    classify_failure,
    require_linked_to_list,
    require_signing_issuer,
    resolve_list_time_headers,
)
from af_mcp_broker.backend_errors import (
    ACTION_LINK,
    ACTION_RELINK,
    ACTION_UNLOCK,
    ActionRequiredError,
    ListDeadlineExceededError,
    NotEntitledForListingError,
    NotLinkedForListingError,
)
from af_mcp_broker.credentials.errors import (
    SESSION_REQUIRED_DETAIL,
    CredentialError,
    CredentialRateLimitedError,
    NeedsUnlockError,
)
from af_mcp_broker.logging import current_request_id
from af_mcp_broker.mcp.diagnostics import register_diagnostic_tools
from af_mcp_broker.mcp.feedback_tools import register_feedback_tools
from af_mcp_broker.mcp.input_required import (
    build_input_required_state,
    request_state_security,
)
from af_mcp_broker.mcp.instructions import compose_agent_instructions
from af_mcp_broker.mcp.middleware.authorization_mw import (
    COMPONENT_OWNERS_STATE,
    AuthorizationMiddleware,
)
from af_mcp_broker.mcp.middleware.entitlement_mw import EntitlementMiddleware
from af_mcp_broker.mcp.middleware.identity_mw import (
    AsgiAuthMiddleware,
    IdentityMiddleware,
)
from af_mcp_broker.mcp.middleware.maintenance_mw import AsgiMaintenanceMiddleware
from af_mcp_broker.mcp.middleware.output_schema_mw import OutputSchemaMiddleware
from af_mcp_broker.retry_after import (
    RateLimiter,
    log_rate_limited,
    retry_after_seconds,
    retry_after_sentence,
)
from af_mcp_broker.service_registry import (
    LINK_IDENTITY_TOOL_NAME,
    LIST_IDENTITIES_TOOL_NAME,
    LIST_MCP_SERVERS_TOOL_NAME,
    ToolRouting,
    identity_provider_url,
)
from af_mcp_broker.service_status import EXPIRED_DETAIL, RELINK_DETAIL
from af_mcp_broker.user_search import UserSearch

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    import httpx2
    from fastmcp import Context
    from fastmcp.client import Client
    from fastmcp.prompts import Prompt
    from fastmcp.resources import Resource, ResourceTemplate
    from fastmcp.tools.base import Tool
    from fastmcp.utilities.versions import VersionSpec

    from af_mcp_broker.authorization import EntitlementPolicy
    from af_mcp_broker.config import IdentityProviderConfig, Settings
    from af_mcp_broker.credentials import (
        CredentialProvider,
        CredentialRegistry,
        IssuedCredential,
    )
    from af_mcp_broker.credentials.broker_issued import BrokerTokenIssuer
    from af_mcp_broker.credmon.guidance import JobCredentialGuide
    from af_mcp_broker.feedback import FeedbackService
    from af_mcp_broker.lint_observations import LintObservationStore
    from af_mcp_broker.maintenance import MaintenanceModeStore
    from af_mcp_broker.metering import MeteringBackend
    from af_mcp_broker.principal import Principal
    from af_mcp_broker.principal_cache import PrincipalCache
    from af_mcp_broker.service_registry import (
        ComponentKind,
        ServiceRegistry,
        ServiceSpec,
    )
    from af_mcp_broker.shared_state import SharedState
    from af_mcp_broker.token_registry import TokenRegistryBackend
    from af_mcp_broker.usage import UsageStore

logger = structlog.get_logger(__name__)


async def _classify_list_failure(exc: Exception, service_name: str) -> tuple[str, str]:
    """Classify a ``_list_tools()`` failure for structured logging.

    Consults the per-service request-scoped state ``_bearer_factory``'s
    list-time branch records (keyed per service since one ``tools/list``
    request fans out to every service concurrently), then applies
    ``classify_failure``'s shared decision core. A ``NotLinkedForListingError``
    (the client factory turned the caller away before any request) is
    ``"not_linked"`` outright, or ``"unauthorized"`` -- the stored credential
    was rejected -- when it says ``rejected``, ``"expired"`` when the stored
    credential ran out, or ``"session_required"`` when the caller's PAT cannot
    check the link at all.
    """
    if isinstance(exc, NotEntitledForListingError):
        return "not_entitled", str(exc)
    if isinstance(exc, NotLinkedForListingError):
        if exc.session_required:
            return "session_required", str(exc)
        if exc.expired:
            return "expired", str(exc)
        return ("unauthorized" if exc.rejected else "not_linked"), str(exc)
    if isinstance(exc, ListDeadlineExceededError):
        return "timeout", str(exc)
    ctx = get_context()
    status = await ctx.get_state(f"__list_credential_status__:{service_name}")
    injected, skip_reason = status if status is not None else (False, None)
    return classify_failure(exc, injected=injected, skip_reason=skip_reason), str(exc)


def _might_be_entitled(
    principal: Principal, spec: ServiceSpec, policy: EntitlementPolicy
) -> bool:
    """Return whether *principal* may list *spec*'s tools at all: whether it holds any permission *spec* can require.

    Runs for a caller with no specific tool_name in hand yet (a tools/list
    request, or a stale-cache _get_tool() refresh), so it is a whole-service
    check. It is not the security boundary: EntitlementMiddleware hides the
    service's tools from a caller with no chance of using any of them, and a
    caller who slips past this and calls one anyway is still stopped by
    AuthorizationMiddleware's real per-tool check. It decides only whether a
    listing is worth attempting: ``_require_entitled_list_principal`` skips
    the service for a caller it rejects, before any credential is minted or
    request sent. True if *spec* has no permission gate at all, or the caller
    holds at least one of the permissions it can require across any of its
    tools.
    """
    required = spec.all_required_permissions()
    return not required or bool(required & get_principal_permissions(principal, policy))


async def _require_entitled_list_principal(
    ctx: Context, spec: ServiceSpec, policy: EntitlementPolicy
) -> Principal:
    """Return the caller's principal for a list-time connection to *spec*, or raise before any credential is minted or request is sent.

    Shared by every credentialed client factory so the rule lives in one
    place. A caller holding none of the permissions *spec* can require is
    skipped with ``NotEntitledForListingError``: EntitlementMiddleware hides
    the service's tools from them, so a listing could only be discarded --
    and a bare request would make a backend that needs a credential answer
    401, logged as a failure. IdentityMiddleware sets the principal on every
    authenticated /mcp request, so its absence is a broker bug, not a caller
    state.
    """
    principal = await ctx.get_state("principal")
    if principal is None:
        msg = (
            f"Cannot list tools for service '{spec.name}': no authenticated "
            "principal on the request context."
        )
        raise RuntimeError(msg)
    if not _might_be_entitled(principal, spec, policy):
        msg = (
            f"Service '{spec.name}' lists its tools only for callers holding "
            "one of its required permissions."
        )
        raise NotEntitledForListingError(msg)
    return principal


async def _identity_token_list_client(
    ctx: Context,
    spec: ServiceSpec,
    credential_registry: CredentialRegistry,
    policy: EntitlementPolicy,
    issuer: BrokerTokenIssuer,
) -> Client:
    """List-time client for an x509/krb5/servicex service: an identity header for a caller who has linked the credential the backend will redeem.

    Minting is a local signature, so there is no network to fail. An
    unentitled caller (``_require_entitled_list_principal``) or an unlinked
    one (``require_linked_to_list``) raises before anything is minted or any
    request is made.
    """
    principal = await _require_entitled_list_principal(ctx, spec, policy)
    await require_linked_to_list(spec, credential_registry, principal)
    token, _ = issuer.mint(
        principal.subject, spec.effective_audience, request_id=current_request_id()
    )
    await ctx.set_state(
        f"__list_credential_status__:{spec.name}",
        (True, None),
        serializable=False,
    )
    return build_client(spec, headers={"Authorization": f"Bearer {token}"})


def _identity_link_url(settings: Settings, alias: str | None) -> str:
    """Build the portal deep link for linking one identity provider.

    Shared by ``_not_linked_error`` (the plain-text hint) and
    ``_action_required_prompt`` (the multi-round-trip prompt) so the URL can
    never drift between the two. Falls back to the bare Identities page when
    *alias* is ``None`` -- shouldn't happen for a service that resolved a
    credential provider at all, but keeps this defensive rather than raising
    a second, more confusing error over a missing join entry.
    """
    if alias is None:
        portal = settings.portal_url.rstrip("/")
        return f"{portal}/identities"
    return identity_provider_url(settings, alias)


def _identity_display_name(
    provider: CredentialProvider,
    alias: str | None,
    identity_provider_configs: dict[str, IdentityProviderConfig] | None,
) -> str:
    """Best human-readable name for the identity a not-linked caller needs to connect.

    Prefers the configured ``IdentityProviderConfig.display_name`` (the same
    text ``af_list_identities``/``af_link_identity`` show), keyed by *alias*
    (``target_to_alias.get(spec.name)``); falls back to the credential
    provider's class name -- the same fallback ``_not_linked_error`` already
    used -- when no alias is known, no config was supplied, or the
    configured provider left ``display_name`` blank.
    """
    if alias is not None and identity_provider_configs is not None:
        cfg = identity_provider_configs.get(alias)
        if cfg is not None and cfg.display_name:
            return cfg.display_name
    return type(provider).__name__


def _action_required_prompt(
    provider: CredentialProvider,
    alias: str | None,
    identity_provider_configs: dict[str, IdentityProviderConfig] | None,
    url: str,
    *,
    rejected: bool,
    expired: bool = False,
) -> str:
    """Return what a multi-round-trip client shows a caller who must link or re-link an identity.

    Names the identity provider (``_identity_display_name``) and the portal
    link, and asks only for a confirmation once the caller is done there.
    """
    display_name = _identity_display_name(provider, alias, identity_provider_configs)
    if rejected:
        return (
            f"Your linked {display_name} credential was rejected. Open {url} to "
            "re-link it, then confirm here to continue."
        )
    if expired:
        return (
            f"Your linked {display_name} credential expired. Open {url} to "
            "re-link it, then confirm here to continue."
        )
    return (
        f"{display_name} must be linked before this can run. Open {url} to link "
        "it, then confirm here to continue."
    )


def _not_linked_error(
    provider: CredentialProvider,
    settings: Settings,
    alias: str | None,
    identity_provider_configs: dict[str, IdentityProviderConfig] | None = None,
    *,
    rejected: bool = False,
    expired: bool = False,
) -> ActionRequiredError:
    """Build the "identity not linked" error, or, when *rejected*, the "credential rejected, re-link" one.

    Shared by ``_bearer_call_client`` and ``_identity_token_call_client`` (via
    ``_require_linked``) so the message text -- and the portal deep link it
    names -- can never drift between them. The text is plain on purpose:
    today's LLM clients relay a URL from a tool error reliably. A client that
    supports multi-round-trip results gets the same link as an input prompt
    instead (``AuthorizationMiddleware``, via ``ActionRequiredError.prompt``).

    *alias* is the identity-provider alias servicing this service
    (``target_to_alias.get(spec.name)``), used to deep-link straight to that
    provider's card via ``_identity_link_url`` -- the same URL
    ``af_link_identity`` (mcp/diagnostics.py) returns. Falls back to the bare
    Identities page (and omits the ``provider=`` argument from the
    ``af_link_identity`` hint) when no alias is known.

    *rejected* is the provider's ``is_rejected()``: the caller did link, and a
    backend rejected the stored credential, so the message is the catalog's
    re-link sentence (``RELINK_DETAIL``) plus the same link and hint.
    *expired* is the provider's ``is_expired()``: the caller did link, and the
    credential ran out with nothing to renew it, so the message is
    ``EXPIRED_DETAIL`` plus the same link and hint.
    """
    url = _identity_link_url(settings, alias)
    prompt = _action_required_prompt(
        provider,
        alias,
        identity_provider_configs,
        url,
        rejected=rejected,
        expired=expired,
    )
    if alias is None:
        link_hint = f"`{LINK_IDENTITY_TOOL_NAME}`"
    else:
        link_hint = f'`{LINK_IDENTITY_TOOL_NAME}` (provider="{alias}")'
    if rejected or expired:
        return ActionRequiredError(
            f"{EXPIRED_DETAIL if expired and not rejected else RELINK_DETAIL} "
            f"Visit {url} to re-link it, or call {link_hint} to get this link.",
            kind=ACTION_RELINK,
            url=url,
            prompt=prompt,
        )
    return ActionRequiredError(
        f"{type(provider).__name__} not linked. Visit {url} to connect it, "
        f"or call {link_hint} to get this link. Call "
        f"`{LIST_IDENTITIES_TOOL_NAME}` to see which identity provider this "
        f"service needs, or `{LIST_MCP_SERVERS_TOOL_NAME}` for this "
        "service's current status.",
        kind=ACTION_LINK,
        url=url,
        prompt=prompt,
    )


def _unlock_required_error(url: str) -> ActionRequiredError:
    """Build the "credential unlock required" error pointing at *url*, the portal page that takes the passphrase.

    The prompt tells the caller to enter the passphrase in the portal; the
    broker never collects it through an MCP prompt.
    """
    return ActionRequiredError(
        f"Credential unlock required. Visit the portal: {url}",
        kind=ACTION_UNLOCK,
        url=url,
        prompt=(
            f"Your credential needs to be unlocked. Open {url} and enter your "
            "passphrase there (never in this chat), then confirm here to continue."
        ),
    )


async def _require_linked(
    provider: CredentialProvider,
    principal: Principal,
    spec: ServiceSpec,
    settings: Settings,
    target_to_alias: dict[str, str] | None,
    identity_provider_configs: dict[str, IdentityProviderConfig] | None = None,
) -> None:
    """Gate a call on *principal* having linked *provider*.

    Shared by every ``auth_type`` branch of ``_make_client_factory``. Returns
    normally (proceed) if already linked -- the common case. Otherwise raises
    ``ActionRequiredError`` (a ``ToolError``): plain text for most clients,
    a multi-round-trip prompt for ones that support it (see
    ``AuthorizationMiddleware``). The retry runs this check again, so linking
    in between is all it takes to proceed.

    A caller whose credential cannot check or use the link (a PAT on a
    provider that needs an interactive sign-in) gets a plain ``ToolError``
    saying so: linking would not help them (issue #601).
    """
    if provider.requires_interactive_session(principal):
        raise ToolError(SESSION_REQUIRED_DETAIL)
    if await provider.is_linked(principal):
        return

    alias = (target_to_alias or {}).get(spec.name)
    rejected = await provider.is_rejected(principal)
    expired = not rejected and await provider.is_expired(principal)
    raise _not_linked_error(
        provider,
        settings,
        alias,
        identity_provider_configs,
        rejected=rejected,
        expired=expired,
    )


@dataclass(frozen=True)
class _LinkGate:
    """What an authorized tools/call to one service must establish about its caller before a credential is minted: an authenticated principal who has linked the service's credential.

    Shared by every credentialed ``auth_type`` so the checks and their order
    live in one place. ``authorize`` gates on linkage BEFORE anything is
    minted: without it an unlinked caller would receive a credential and the
    failure would only surface as whatever generic error the service's own
    redeem call produced, never a "go link your identity" message.
    """

    spec: ServiceSpec
    credential_registry: CredentialRegistry
    settings: Settings
    target_to_alias: dict[str, str] | None
    identity_provider_configs: dict[str, IdentityProviderConfig] | None

    async def authorize(self, ctx: Context) -> tuple[CredentialProvider, Principal]:
        """Return the service's credential provider and the caller's principal, or raise a ``ToolError`` before anything is minted."""
        principal = await ctx.get_state("principal")
        if principal is None:
            # identity_mw should always have set this by now; fail closed
            # rather than mint a credential for no one.
            raise ToolError("No authenticated principal available for this tool call")

        try:
            provider = await self.credential_registry.resolve(self.spec.name)
        except KeyError as exc:
            raise ToolError(str(exc)) from exc

        await _require_linked(
            provider,
            principal,
            self.spec,
            self.settings,
            self.target_to_alias,
            self.identity_provider_configs,
        )
        return provider, principal


async def _is_authorized_call(ctx: Context, spec: ServiceSpec) -> bool:
    """Whether the current request is an authorized tools/call, resources/read or prompts/get targeting *spec*, as opposed to a listing or any other invocation of its client factory.

    ``authorized_call_target`` is request-scoped state set by
    ``AuthorizationMiddleware`` right before it calls ``call_next``.
    """
    return await ctx.get_state("authorized_call_target") == spec.name


async def _identity_token_call_client(
    ctx: Context, gate: _LinkGate, issuer: BrokerTokenIssuer
) -> Client:
    """Call-time client for an x509/krb5/servicex service: an AF Broker Identity Token the service redeems the caller's credential with.

    Identity assertion only (sub/aud): the service redeems the proxy, ticket
    or access token server-side with this token and has no use for POSIX
    claims.
    """
    _provider, principal = await gate.authorize(ctx)
    token, _ = issuer.mint(
        principal.subject,
        gate.spec.effective_audience,
        request_id=current_request_id(),
    )
    return build_client(gate.spec, headers={"Authorization": f"Bearer {token}"})


async def _issue_call_credential(
    provider: CredentialProvider,
    principal: Principal,
    spec: ServiceSpec,
    settings: Settings,
    alias: str | None,
) -> IssuedCredential:
    """Mint *principal*'s credential for *spec*, turning a provider failure into the ``ToolError`` the caller sees.

    *alias* is the identity-provider alias servicing *spec*
    (``target_to_alias.get(spec.name)``); an unlock error links to that
    provider's card on the portal's Identities page via ``_identity_link_url``.
    """
    try:
        return await provider.issue(principal, spec.name)
    except NeedsUnlockError as exc:
        # The person reading this opens the link in a browser, so it names the
        # portal page where they unlock, not exc.unlock_endpoint: that is a
        # POST-only /v1 path for API clients.
        raise _unlock_required_error(_identity_link_url(settings, alias)) from exc
    except CredentialError as exc:
        # Providers raise CredentialError (401 session expired, 404 no
        # stored token, ...) rather than NeedsUnlockError -- surface its
        # detail as the tool error, the text /v1 sends as the body.
        if isinstance(exc, CredentialRateLimitedError):
            wait = retry_after_seconds(exc.retry_after)
            log_rate_limited(
                subject=principal.subject,
                limiter=RateLimiter.CREDENTIAL_SERVICE,
                retry_after_seconds=wait,
            )
            raise ToolError(f"{exc.detail} {retry_after_sentence(wait)}") from exc
        raise ToolError(exc.detail) from exc


async def _bearer_call_client(ctx: Context, gate: _LinkGate) -> Client:
    """Call-time client for a bearer service: the caller's own minted credential as ``Authorization: Bearer``."""
    provider, principal = await gate.authorize(ctx)
    alias = (gate.target_to_alias or {}).get(gate.spec.name)
    cred = await _issue_call_credential(
        provider, principal, gate.spec, gate.settings, alias
    )
    call_headers, on_unauthorized = bearer_injection(provider, principal, cred)
    return build_client(
        gate.spec, headers=call_headers, on_unauthorized=on_unauthorized
    )


async def _bearer_list_client(
    ctx: Context,
    spec: ServiceSpec,
    credential_registry: CredentialRegistry,
    policy: EntitlementPolicy,
) -> Client:
    """List-time client for a bearer service: a best-effort credential when the caller is entitled, an ``NotLinkedForListingError`` when they have not linked it.

    See ``_make_client_factory``'s docstring for why a best-effort mint is
    attempted here rather than skipped outright, and
    ``resolve_list_time_headers`` for the non-fatal failure handling this
    requires.
    """
    principal = await _require_entitled_list_principal(ctx, spec, policy)
    resolved = await resolve_list_time_headers(spec, credential_registry, principal)
    # Keyed per service (not a single shared key) since one
    # tools/list request fans out to every service's factory
    # concurrently -- see _classify_list_failure's use of this.
    await ctx.set_state(
        f"__list_credential_status__:{spec.name}",
        (resolved.headers is not None, resolved.skip_reason),
        serializable=False,
    )
    return build_client(
        spec,
        headers=resolved.headers or {},
        on_unauthorized=resolved.on_unauthorized,
    )


def _identity_token_factory(
    gate: _LinkGate, policy: EntitlementPolicy, issuer: BrokerTokenIssuer
) -> ClientFactoryT:
    """Client factory for an x509/krb5/servicex service."""

    async def _factory() -> Client:
        ctx = get_context()
        if not await _is_authorized_call(ctx, gate.spec):
            return await _identity_token_list_client(
                ctx, gate.spec, gate.credential_registry, policy, issuer
            )
        return await _identity_token_call_client(ctx, gate, issuer)

    return _factory


def _bearer_factory(gate: _LinkGate, policy: EntitlementPolicy) -> ClientFactoryT:
    """Client factory for a bearer service."""

    async def _factory() -> Client:
        ctx = get_context()
        if not await _is_authorized_call(ctx, gate.spec):
            return await _bearer_list_client(
                ctx, gate.spec, gate.credential_registry, policy
            )
        return await _bearer_call_client(ctx, gate)

    return _factory


def _make_client_factory(
    spec: ServiceSpec,
    credential_registry: CredentialRegistry,
    settings: Settings,
    policy: EntitlementPolicy,
    *,
    broker_token_issuer: BrokerTokenIssuer | None = None,
    target_to_alias: dict[str, str] | None = None,
    identity_provider_configs: dict[str, IdentityProviderConfig] | None = None,
) -> ClientFactoryT:
    """Build a ProxyProvider client_factory for one service.

    Security property: constructing a ``BackendClient`` (a plain ``Client``
    that only swaps in a result-relaying session class) around an explicit
    transport object never sets ``forward_incoming_headers`` -- its
    ``TransportOptions`` leave it at the default of False. fastmcp's ``ProxyClient`` convenience
    wrapper unconditionally sets that flag to True for HTTP transports
    (intended for proxies that should forward the caller's credentials), so
    it is deliberately not used here: the broker's own AF-internal bearer
    token must never reach a service regardless. The ``headers`` passed to
    the transport below come exclusively from a credential this factory
    itself minted -- never copied from the inbound request -- so passing
    them does not reintroduce that forwarding behavior.

    Trace-context propagation extends the same invariant, for the trace keys
    specifically: no inbound HTTP header -- ``traceparent`` included -- is
    ever forwarded to a service. The ``Client`` built here (fastmcp's
    ``Client.call_tool``) injects the broker's own then-current span context
    into the outbound MCP request's ``_meta`` (SEP-414), which is
    broker-generated by construction: the inbound ``_meta`` traceparent is
    only ever parsed as a remote parent of AuthorizationMiddleware's span
    (see mcp/middleware/authorization_mw.py). Confirmed still true on
    fastmcp v4: ``telemetry.inject_trace_context`` spreads its own
    ``trace_meta`` keys *after* whatever meta it was given
    (``{**meta, **trace_meta}``), unconditionally overwriting any
    ``traceparent``/``tracestate`` a caller's own ``_meta`` supplied --
    except when telemetry is off (``FASTMCP_TELEMETRY_MODE=off``), where
    ``inject_trace_context`` is a bare passthrough and a caller-supplied
    traceparent would cross unmodified; low-stakes (nothing consumes it on
    the backend side without telemetry enabled there too), but worth
    knowing if telemetry is ever toggled off selectively.

    **Non-trace ``_meta`` keys are not universally blocked (fastmcp v4).**
    ``ProxyTool.run()``'s own
    ``_forwardable_request_meta`` (``server/providers/proxy.py``)
    forwards the inbound request's progress-token, task, and
    application-metadata ``_meta`` keys verbatim to the backend -- only the
    three connection-owned keys (protocol version, client info, client
    capabilities) are stripped. This is fastmcp's own proxy-dispatch code
    (``ProxyTool.run()``/``_relay_read_resource()``), a layer above the
    ``Client``/``client_factory`` this function builds, and applies
    regardless of ``auth_type``. Not a security regression for anything
    this module gates (no credential or header data rides in application
    ``_meta``), but it means a caller can pass arbitrary ``_meta``
    through to a backend that reads it.

    ``auth_type`` selects the branch:
      - "none": no credential is resolved at all; the service needs no
        per-user credential (e.g. it authorizes via a platform k8s SA).
      - "x509": inject an AF Broker Identity Token (aud = this service);
        the service redeems the caller's VOMS proxy server-side via
        POST /v1/credentials/x509/redeem (issue #112's "service calls
        back" wire format). The proxy PEM itself never transits the
        aggregator. Gated on ``credential_registry``'s linkage the same way
        as "bearer" below (see ``_not_linked_error``) before any token is
        minted -- ``target_to_alias`` supplies the alias used to build that
        error's portal deep link.
      - "krb5": identical "mint and inject, let the backend redeem
        separately" shape as "x509" above, just against
        POST /v1/credentials/krb5/redeem instead -- no krb5 ccache ever
        transits the aggregator either. No ``services.yaml`` entry declares
        this ``auth_type`` (plumbing only, per the krb5-credentials-
        redeem plan).
      - "bearer" (default): resolves the caller's Principal from the
        current request context, mints a credential in-process through the
        service's ``CredentialProvider.issue``, and injects it as
        ``Authorization: Bearer``.
        This branch is async because minting a credential requires
        awaiting the credential provider; ``ProxyTool._get_client()``
        already awaits the factory's return value when it is awaitable.

    The "x509", "krb5", and "bearer" branches all key off ``authorized_call_target``
    (request-scoped state set by ``AuthorizationMiddleware`` right before it
    calls ``call_next``) to tell an authorized tools/call targeting this
    service apart from any other invocation reaching this factory --
    ``ProxyTool.run()`` always hits the former; ``ProxyProvider._list_tools()``
    (which answers a ``tools/list`` request, and which ``_get_tool()`` also
    calls on a stale-cache lookup) hits the latter, and the two are otherwise
    indistinguishable from inside this factory.

    For "x509" (and "krb5" and "servicex", identically), absent the
    authorized-call signal the factory attaches an identity header for a
    caller who has linked the credential, and raises ``NotLinkedForListingError``
    for one who has not -- before minting anything or contacting the
    backend, so that service simply contributes no tools to that caller's
    list. A caller holding none of the service's permissions
    (``_might_be_entitled``) is skipped the same way, with
    ``NotEntitledForListingError``, for every auth type below.

    For "bearer", skipping credential resolution entirely during a listing
    would be "wasteful and wrong" in the way described above: a service whose
    MCP endpoint itself requires a bearer token to respond to ``tools/list``
    (rucio-mcp) would 401 on every listing and be permanently invisible to
    every caller, with no user-facing error at all (issue #121). So the
    factory attempts a *best-effort* mint during a listing too, gated on the caller holding at least one of the service's
    required permissions (``_might_be_entitled``, a coarser whole-service
    version of the per-tool check ``AuthorizationMiddleware`` uses) -- the
    in-process ``CredentialCache`` already makes repeat mints for the same
    ``(uid, target)`` cheap, so
    the mint is not wasteful. A caller who has not linked the credential
    gets no listing at all, exactly like x509/krb5/servicex above: the
    factory raises ``NotLinkedForListingError`` before minting anything or
    contacting the backend (``_ObservableProxyProvider._get_tool`` then
    resolves a direct call to one of its tools to a stand-in, so the caller
    still gets the not-linked error). Any other failure to mint (no provider
    configured, a mint error) does NOT prevent the connection
    attempt, unlike the authorized tools/call path below -- see
    ``resolve_list_time_headers``'s docstring for why raising there instead
    would reintroduce a worse bug (a permanently unpopulated schema cache
    poisoning a *different* caller's later, genuinely authorized tools/call).
    ``_ObservableProxyProvider`` (below) classifies and structured-logs
    whatever the resulting connection attempt produces, then lets it
    propagate so the existing warn-and-skip behavior drops the service from
    the list exactly like a dead service would.

    This does mean a listing fetched with one user's credential can leave
    ``ProxyProvider``'s ``_tools_cache`` (used by ``_get_tool()`` for
    individual by-name lookups, e.g. during a tools/call's tool resolution)
    holding a schema fetched under a different principal than the one who
    next triggers a stale-cache refresh. Harmless for tool *schemas*
    (name/description/parameters) that aren't user-specific -- true for
    rucio-mcp, one ``--read-only`` tool set per site -- since each
    ``ProxyTool`` only carries a reference back to this same
    ``client_factory`` (which mints fresh per call) rather than a baked-in
    credential. A service whose tool list genuinely does personalize per
    caller should set ``ServiceSpec.tools_cache_ttl: 0`` to disable that
    cache outright -- ``_ObservableProxyProvider``'s own per-(subject,
    service) ``tools/list`` cache (issue #320) honors the same knob, so a 0
    there disables both.
    """
    if spec.auth_type == "none":

        def _none_factory() -> Client:
            return build_client(spec)

        return _none_factory

    gate = _LinkGate(
        spec,
        credential_registry,
        settings,
        target_to_alias,
        identity_provider_configs,
    )
    if spec.auth_type in ("x509", "krb5", "servicex"):
        issuer = require_signing_issuer(spec, broker_token_issuer)
        return _identity_token_factory(gate, policy, issuer)

    return _bearer_factory(gate, policy)


# Negative-cache TTL for a failed per-subject listing (issue #320): short
# enough that an outage recovers quickly, long enough that a client hammering
# tools/list or reconnecting in a storm doesn't re-hit a backend that just
# 401'd or timed out on every single listing. Shared by all four listing kinds (tools, resources,
# resource templates, prompts) -- a failed listing is a failed listing
# regardless of which kind fetched it.
_NEGATIVE_LIST_CACHE_TTL_SECONDS: float = 30.0


class _SubjectListCacheEntry(ABC):
    """One subject's cached listing outcome against one service and one kind (tools/resources/resource templates/prompts) -- either a successful listing (``_CachedItems``) or a failure to re-raise (``_CachedFailure``).

    ``timestamp`` is a ``time.monotonic()`` reading, compared against the
    entry's own TTL (``_cache_ttl`` for a success, ``_NEGATIVE_LIST_CACHE_TTL_SECONDS``
    for a failure) by ``is_fresh`` -- mirroring fastmcp's own ``_CacheEntry``
    in ``server/providers/proxy.py``, which this cache sits above rather than
    replaces (see ``_ObservableProxyProvider._cached_list``'s docstring).
    """

    __slots__ = ("timestamp",)

    def __init__(self, *, timestamp: float) -> None:
        self.timestamp = timestamp

    @abstractmethod
    def ttl(self, success_ttl: float) -> float:
        """How long this entry stays fresh, given the TTL a successful listing gets."""

    @abstractmethod
    def serve(self) -> Sequence[Any]:
        """Return the cached listing, or re-raise the cached failure."""

    def is_fresh(self, success_ttl: float) -> bool:
        return (time.monotonic() - self.timestamp) < self.ttl(success_ttl)


class _CachedItems(_SubjectListCacheEntry):
    """A successful listing."""

    __slots__ = ("items",)

    def __init__(self, *, items: Sequence[Any], timestamp: float) -> None:
        super().__init__(timestamp=timestamp)
        self.items = items

    def ttl(self, success_ttl: float) -> float:
        return success_ttl

    def serve(self) -> Sequence[Any]:
        return self.items


class _CachedFailure(_SubjectListCacheEntry):
    """A failed listing, cached so a backend that just 401'd or timed out is not re-hit on every call."""

    __slots__ = ("error",)

    def __init__(self, *, error: Exception, timestamp: float) -> None:
        super().__init__(timestamp=timestamp)
        self.error = error

    def ttl(self, success_ttl: float) -> float:  # noqa: ARG002 -- a failure's TTL does not depend on the success TTL
        return _NEGATIVE_LIST_CACHE_TTL_SECONDS

    def serve(self) -> Sequence[Any]:
        raise self.error


class _SubjectListCacheKey(NamedTuple):
    """Whose listing a ``_SubjectListCacheEntry`` holds: one listing *kind* for one *subject*, signed in one way.

    ``by_pat`` (``Principal.authenticated_by_pat``) is in the key because a
    listing's outcome can depend on how the caller signed in, not only on who
    they are: a PAT cannot obtain a credential that needs the caller's
    Keycloak session (``session_required``), so the same user's PAT and
    Keycloak session can see different listings (issue #621). The kind of
    credential is enough; every PAT of one user lists the same, so keying on
    the token itself would only multiply cold listings.
    """

    kind: str
    subject: str
    by_pat: bool


# How many unroutable tool names one aggregator.tool_prefix_mismatch warning
# carries; the full set is on GET /v1/admin/tool-mapping-drift.
_PREFIX_MISMATCH_LOG_SAMPLE = 5


class _ObservableProxyProvider(ProxyProvider):
    """ProxyProvider that structured-logs a classified reason when its ``tools/list`` fails, then re-raises so ``AggregateProvider``'s existing ``provider_error_strategy="warn"`` still drops this service's contribution and keeps every other service's listing unaffected -- exactly today's degrade-gracefully behavior, just with an ``aggregator.service_list_failed`` structlog event on record instead of only fastmcp's own unparseable stdlib WARNING (see issue #121).

    Overrides only the private ``_list_tools()`` extension hook that
    ``fastmcp.server.providers.proxy.ProxyProvider`` (pinned at 4.2.6, see
    pixi.lock) itself documents as a subclassing point -- but it's still
    third-party internals, not a public contract fastmcp guarantees stable.
    If ``_list_tools()``'s signature, its call sites (``_get_tool()``'s
    stale-cache refresh in particular -- see ``resolve_list_time_headers``'s
    docstring for why that path matters here), or its cache-write-only-on-
    success behavior change on a future fastmcp bump, re-check this class.

    Also records the classified reason onto ``registry`` (ServiceRegistry.
    record_list_failure) so /v1/catalog's per-service status derivation
    (issue #123) can factor in a recent listing failure -- e.g. downgrading
    an otherwise "available" service to "unavailable" -- without an extra
    live probe of its own. A subsequent successful listing clears that
    recorded reason (ServiceRegistry.clear_list_failure) -- otherwise a
    service that recovers from one transient failure would keep reporting
    "unavailable" for the life of the process, since record_list_failure()
    on its own has no expiry or reset path.

    ``_list_tools()`` additionally caches per (caller subject, this service)
    -- issue #320: fastmcp's own ``ProxyProvider._list_tools()`` never
    consults ``_tools_cache`` (only ``_get_tool()`` does), so every client
    ``tools/list`` re-lists every backend, redeeming a per-user credential
    for each, and a reconnect storm repeats that for every client. The cache
    bounds those redemptions per user and hosts the negative cache. (It
    originally also absorbed the mcp SDK's SEP-2243 ``Mcp-Param-*``
    validation, which listed every backend before each argument-bearing
    ``tools/call``; fastmcp >=4.2 serves the SDK's ``get_tool_input_schema``
    hook from its own schema cache, so that path no longer lists at all.)
    Keyed per subject rather than one shared/merged
    listing, because a listing's outcome can depend on the caller's
    credential (rucio-mcp 401s an unlinked caller); see ``_list_tools``'s own
    docstring for the caching mechanics.

    ``_list_resources()``/``_list_resource_templates()``/``_list_prompts()``
    are cached the same way, via the shared ``_cached_list()`` helper: fastmcp's
    base implementations of those three never consult their own freshness
    caches either (same "only the per-lookup ``_get_*`` does" gap as
    ``_list_tools``), so a client reconnecting and re-listing resources or
    prompts fanned out to every backend uncached exactly like tools/list did
    before issue #320. The classify/log/``record_list_failure`` behavior
    above stays tools-only (fastmcp's ``ProxyProvider`` has no equivalent
    failure-classification hook for the other three kinds) -- only the
    per-subject caching mechanics are shared.

    ``exclude_tools`` (issue #173) omits configured native tool names from
    ``_list_tools_uncached``'s return -- so they're absent from every kind of
    tools/list, cached or not -- AND makes ``_get_tool()`` return ``None`` for
    them before delegating, exactly like ``_route_prefix``'s short-circuit
    above. Both are necessary: fastmcp's base ``_get_tool()`` (which
    ``super()._get_tool()`` below calls) reads ``self._tools_cache`` directly,
    a plain instance attribute the base ``_list_tools()`` writes with the
    *unfiltered* upstream listing as a side effect -- filtering only this
    class's own ``_list_tools()`` return value never touches that attribute,
    so a direct ``tools/call`` for an excluded name would still resolve it
    from the untouched cache.
    """

    def __init__(
        self,
        service_name: str,
        client_factory: ClientFactoryT,
        registry: ServiceRegistry,
        *,
        policy: EntitlementPolicy,
        cache_ttl: float | None = None,
        route_prefix: str | None = None,
        exclude_tools: frozenset[str] = frozenset(),
        list_timeout_seconds: float | None = None,
    ) -> None:
        super().__init__(client_factory, cache_ttl=cache_ttl)
        self._service_name = service_name
        # Decides who may list this service's resources, resource templates
        # and prompts (see _may_list_components).
        self._policy = policy
        # Deadline for one upstream tools/list including the client factory's
        # credential setup; None disables it (see _list_tools_uncached).
        self._list_timeout_seconds = list_timeout_seconds
        self._registry = registry
        # Set only for an un-namespaced service (apply_namespace: false):
        # fastmcp's prefix-based dispatch skips that filtering for an
        # un-namespaced mount, so this provider is asked about EVERY tool
        # name in an aggregate tools/call, not just its own.
        self._route_prefix = route_prefix
        self._exclude_tools = exclude_tools
        # Set the first time _list_tools_uncached finds an exclude_tools name
        # missing from the backend's own listing (likely a typo) -- so that
        # warning fires once per service for the life of this provider
        # instance, not on every uncached tools/list.
        self._warned_missing_exclude_tools = False
        # Per-(kind, subject, by_pat) listing cache (issue #320, generalized
        # to every listing kind -- tools/resources/resource templates/prompts
        # -- see _cached_list's docstring; by_pat from issue #621, see
        # _SubjectListCacheKey). Pruned opportunistically on every write
        # (_prune_subject_list_cache), never on a timer, so memory stays
        # bounded by recently active keys without a separate cleanup task.
        self._subject_list_cache: dict[
            _SubjectListCacheKey, _SubjectListCacheEntry
        ] = {}
        # One asyncio.Lock per key, created on first use and never removed
        # -- cheap (naturally bounded by the number of distinct kinds x
        # subjects x credential kinds this service has ever listed for), and
        # lets N concurrent cache-miss callers for the SAME key share one
        # upstream listing instead of each triggering their own
        # (single-flight). Different keys and different services (each
        # provider has its own lock dict) never block each other.
        self._subject_list_locks: dict[_SubjectListCacheKey, asyncio.Lock] = {}

    async def _get_tool(
        self, name: str, version: VersionSpec | None = None
    ) -> Tool | None:
        # A name that doesn't start with this un-namespaced service's own
        # prefix can never be one of its tools -- return None without the
        # cold-cache tools/list round trip (and the per-user credential mint
        # inside client_factory) that asking anyway would otherwise cost.
        if self._route_prefix is not None and not name.startswith(
            f"{self._route_prefix}_"
        ):
            return None
        # Configured off (issue #173): return None BEFORE delegating, so a
        # direct tools/call can never reach the backend tool -- see this
        # class's docstring on why filtering _list_tools()'s return value
        # alone isn't enough. AuthorizationMiddleware answers a caller
        # entitled to the service with the exclusion's reason (issue #575)
        # before resolution gets here.
        if name in self._exclude_tools:
            return None
        try:
            return await super()._get_tool(name, version)
        except NotLinkedForListingError:
            # An unlinked caller's listing is skipped, so there is no schema
            # to resolve this name against. For an authorized tools/call of
            # this service, resolve it to a schema-less stand-in instead:
            # AggregateProvider swallows a resolution failure into a bare
            # "Unknown tool", whereas running the stand-in reaches
            # client_factory's authorized branch and its friendly not-linked
            # error (issue #311).
            ctx = get_context()
            if await ctx.get_state("authorized_call_target") != self._service_name:
                raise
            return ProxyTool.from_mcp_tool(
                self.client_factory, McpTool(name=name, input_schema={"type": "object"})
            )

    async def _get_resource(
        self, uri: str, version: VersionSpec | None = None
    ) -> Resource | None:
        resource = await super()._get_resource(uri, version)
        if resource is not None:
            await self._record_component_owner()
        return resource

    async def _get_resource_template(
        self, uri: str, version: VersionSpec | None = None
    ) -> ResourceTemplate | None:
        template = await super()._get_resource_template(uri, version)
        if template is not None:
            await self._record_component_owner()
        return template

    async def _get_prompt(
        self, name: str, version: VersionSpec | None = None
    ) -> Prompt | None:
        prompt = await super()._get_prompt(name, version)
        if prompt is not None:
            await self._record_component_owner()
        return prompt

    async def _record_component_owner(self) -> None:
        """Name this service as an owner of the component being resolved, when ``AuthorizationMiddleware`` is collecting owners (issue #600).

        A URI or prompt name carries no service prefix, and fastmcp resolves
        it by asking every provider at once, so the provider that finds it is
        the only thing that knows which service serves it. Outside the
        middleware's own lookup (``COMPONENT_OWNERS_STATE`` unset, or no
        request at all) there is nothing to record.
        """
        try:
            ctx = get_context()
        except RuntimeError:
            return
        owners = await ctx.get_state(COMPONENT_OWNERS_STATE)
        if owners is not None:
            owners.add(self._service_name)

    async def _may_list_components(self, kind: ComponentKind) -> bool:
        """Whether the caller may see this service's components of *kind*: whether they hold the permission those require (``__resource__`` or ``__prompt__``, else the default).

        The rule ``AuthorizationMiddleware`` applies to reading one
        (``ServiceRegistry.required_permission_for_component``), so what is
        listed is what is readable. Stricter than ``_might_be_entitled``: a
        caller holding only a per-tool permission of a dict form sees the
        tools it grants, and the service's components only where
        ``__resource__``, ``__prompt__`` or ``__default__`` grants them. No
        principal means no listing (fail closed).
        """
        try:
            ctx = get_context()
        except RuntimeError:
            return False
        principal = await ctx.get_state("principal")
        spec = self._registry.get(self._service_name)
        if principal is None or spec is None:
            return False
        allow, _ = check_entitlement(
            principal,
            self._registry.required_permission_for_component(spec, kind),
            spec.name,
            self._policy,
        )
        return allow

    def invalidate_subject(self, subject: str) -> None:
        """Drop *subject*'s cached listing entries (success or failure), for every kind (tools, resources, resource templates, prompts), for this service, and the caller-specific failure reason recorded for *subject* against it.

        Called when *subject*'s linked identity changes -- see
        ``invalidate_subject_cache`` (module-level, below) for the wiring
        across every provider on a link/unlink/credential-revocation event.
        The caller-specific reason (``ServiceRegistry.clear_caller_list_failure``)
        goes with the cached entries because both describe the credential state
        being replaced; the next listing records whatever is true afterwards.
        A service-wide reason is left alone: a credential change says nothing
        about whether the backend is up. A
        subject with nothing cached is a silent no-op. Leaves
        ``_subject_list_locks`` alone: an in-flight refresh for *subject* (if
        any) is unaffected, and the next cache miss just creates a fresh lock.
        """
        stale = [key for key in self._subject_list_cache if key.subject == subject]
        for key in stale:
            del self._subject_list_cache[key]
        self._registry.clear_caller_list_failure(self._service_name, subject)

    def invalidate_all_subjects(self) -> None:
        """Drop every subject's cached listing entries for this service, and each of those subjects' caller-specific failure reasons.

        For a replica that may have missed invalidation messages (see
        ``cache_invalidation.ListCacheInvalidator``): it cannot tell which
        subjects changed, so it forgets all of them. Like
        ``invalidate_subject``, leaves the service-wide failure reason and
        ``_subject_list_locks`` alone.
        """
        for subject in {key.subject for key in self._subject_list_cache}:
            self.invalidate_subject(subject)

    def _prune_subject_list_cache(self) -> None:
        """Drop every expired entry, so the cache dict never grows past recently active keys."""
        expired = [
            key
            for key, entry in self._subject_list_cache.items()
            if not entry.is_fresh(self._cache_ttl)
        ]
        for key in expired:
            del self._subject_list_cache[key]

    async def _caller_subject(self, kind: str) -> str | None:
        """Best-effort ``Principal.subject`` from the current fastmcp request context, or ``None`` (see ``_caller_principal``)."""
        principal = await self._caller_principal(kind)
        return None if principal is None else principal.subject

    async def _caller_principal(self, kind: str) -> Principal | None:
        """Best-effort ``Principal`` from the current fastmcp request context, or ``None``.

        ``None`` covers both "no active context at all" (``get_context()``
        raises ``RuntimeError`` outside a request -- exercised directly by
        several existing tests that call ``_list_tools()`` without patching
        it) and "context exists but carries no principal" -- both mean
        "bypass the per-subject cache" to ``_cached_list``. Either bypass
        reason is logged at debug level (``aggregator.list_cache_bypass``,
        with this service and the listing *kind* involved) since it would
        otherwise be invisible -- a caller silently falling through this path
        loses the caching this class exists to provide, and that was exactly
        the kind of thing that made issue #320's production investigation
        hard.
        """
        try:
            ctx = get_context()
        except RuntimeError:
            logger.debug(
                "aggregator.list_cache_bypass",
                service=self._service_name,
                kind=kind,
                reason="no_context",
            )
            return None
        principal = await ctx.get_state("principal")
        if principal is None:
            logger.debug(
                "aggregator.list_cache_bypass",
                service=self._service_name,
                kind=kind,
                reason="no_principal",
            )
            return None
        return principal

    def _fresh_subject_entry(
        self, key: _SubjectListCacheKey
    ) -> _SubjectListCacheEntry | None:
        """Return the *key* cache entry if it's still fresh under its own TTL (success: ``_cache_ttl``; failure: the negative TTL), else ``None``."""
        entry = self._subject_list_cache.get(key)
        if entry is None:
            return None
        return entry if entry.is_fresh(self._cache_ttl) else None

    async def _cached_list(
        self, kind: str, fetch: Callable[[], Awaitable[Sequence[Any]]]
    ) -> Sequence[Any]:
        """Serve *fetch*'s result from the per-(kind, subject, by_pat) cache for this service, single-flighted per key -- issue #320, generalized beyond tools.

        Shared mechanics for all four listing kinds this provider caches
        (tools, resources, resource templates, prompts): no active request
        context, no principal on it, or ``ServiceSpec.tools_cache_ttl: 0``
        (``self._cache_ttl <= 0``) bypass the cache entirely, calling *fetch*
        straight through every time, exactly fastmcp's own uncached
        behavior. Otherwise, a fresh cached entry (success or failure) is
        served directly by ``_serve_or_raise``. A cache miss or expired entry
        takes an ``asyncio.Lock`` keyed by the same ``_SubjectListCacheKey``
        before refreshing, so concurrent callers for the same key share
        one upstream listing (single-flight) rather than each triggering
        their own; the entry is re-checked after acquiring the lock in case
        another task already refreshed it while this one was waiting.

        *fetch* is the only thing that differs across kinds -- for tools
        it's ``_list_tools_uncached`` (classify/log/record_list_failure on
        top of the upstream call); for the other three it's simply fastmcp's
        own ``super()._list_resources``/etc, since those have no equivalent
        failure-classification hook to preserve.
        """
        principal = await self._caller_principal(kind)
        if principal is None or self._cache_ttl <= 0:
            return await fetch()

        key = _SubjectListCacheKey(
            kind=kind,
            subject=principal.subject,
            by_pat=principal.authenticated_by_pat,
        )
        entry = self._fresh_subject_entry(key)
        if entry is not None:
            return entry.serve()

        lock = self._subject_list_locks.setdefault(key, asyncio.Lock())
        async with lock:
            entry = self._fresh_subject_entry(key)
            if entry is not None:
                return entry.serve()

            try:
                items = await fetch()
            except Exception as exc:
                # A 401 for an injected credential has just made its
                # provider refresh or reject it (issue #344, report_401), so
                # the next listing must try again rather than replay this
                # failure; every other failure is negative-cached. A caller
                # turned away before any request (NotLinkedForListingError, even
                # for a rejected credential) is cached too: _get_tool relies
                # on replaying it to resolve a direct call to the stand-in
                # instead of re-running the client factory's authorized
                # branch, whose friendly error AggregateProvider swallows.
                # An unentitled caller is never cached: the check costs no
                # request, and a permission granted since must apply at once.
                reason, _ = await _classify_list_failure(exc, self._service_name)
                if reason != "not_entitled" and (
                    reason != "unauthorized"
                    or isinstance(exc, NotLinkedForListingError)
                ):
                    self._subject_list_cache[key] = _CachedFailure(
                        error=exc, timestamp=time.monotonic()
                    )
                    self._prune_subject_list_cache()
                raise
            else:
                self._subject_list_cache[key] = _CachedItems(
                    items=items, timestamp=time.monotonic()
                )
                self._prune_subject_list_cache()
                return items

    # The public list_* methods are what AggregateProvider calls, and it logs a
    # WARNING for any exception they raise. A caller who has not linked the
    # credential is an expected skip, already on record as an INFO
    # ``aggregator.service_list_failed`` event, so these report an empty
    # listing for it instead. Only the public methods catch: ``_get_tool``
    # and the per-subject cache go through ``_list_*`` and still see the
    # exception, which they rely on.

    async def list_tools(self) -> Sequence[Tool]:
        """List this service's tools, or none for a caller who has not linked the credential or holds none of its permissions."""
        try:
            return await super().list_tools()
        except (NotLinkedForListingError, NotEntitledForListingError):
            return []

    async def list_resources(self) -> Sequence[Resource]:
        """List this service's resources, or none for a caller who has not linked the credential or lacks its default permission."""
        if not await self._may_list_components("resource"):
            return []
        try:
            return await super().list_resources()
        except (NotLinkedForListingError, NotEntitledForListingError):
            return []

    async def list_resource_templates(self) -> Sequence[ResourceTemplate]:
        """List this service's resource templates, or none for a caller who has not linked the credential or lacks its default permission."""
        if not await self._may_list_components("resource"):
            return []
        try:
            return await super().list_resource_templates()
        except (NotLinkedForListingError, NotEntitledForListingError):
            return []

    async def list_prompts(self) -> Sequence[Prompt]:
        """List this service's prompts, or none for a caller who has not linked the credential or lacks its default permission."""
        if not await self._may_list_components("prompt"):
            return []
        try:
            return await super().list_prompts()
        except (NotLinkedForListingError, NotEntitledForListingError):
            return []

    async def _list_tools(self) -> Sequence[Tool]:
        """List this service's tools, cached per (caller subject, this service) -- issue #320. See ``_cached_list`` for the caching mechanics; ``_list_tools_uncached`` is the tools-specific fetch (classify/log/record_list_failure)."""
        return await self._cached_list("tools", self._list_tools_uncached)

    async def _list_resources(self) -> Sequence[Resource]:
        """List this service's resources, cached the same way as ``_list_tools`` (see ``_cached_list``) -- no classify/log/record_list_failure side effects (tools-only)."""
        return await self._cached_list("resources", super()._list_resources)

    async def _list_resource_templates(self) -> Sequence[ResourceTemplate]:
        """List this service's resource templates, cached the same way as ``_list_tools`` (see ``_cached_list``) -- no classify/log/record_list_failure side effects (tools-only)."""
        return await self._cached_list(
            "resource_templates", super()._list_resource_templates
        )

    async def _list_prompts(self) -> Sequence[Prompt]:
        """List this service's prompts, cached the same way as ``_list_tools`` (see ``_cached_list``) -- no classify/log/record_list_failure side effects (tools-only)."""
        return await self._cached_list("prompts", super()._list_prompts)

    async def _list_tools_uncached(self) -> Sequence[Tool]:
        """Do the actual upstream ``tools/list`` -- classify/log/record on failure, clear/warn-on-mismatch on success.

        The body of ``_list_tools()`` that runs upstream (issue #320's cache
        wraps it), called only on a per-subject cache miss (or when that cache is bypassed
        entirely) rather than on every ``tools/list``.
        """
        try:
            tools = await self._list_tools_within_deadline()
        except Exception as exc:
            reason, detail = await _classify_list_failure(exc, self._service_name)
            subject = await self._caller_subject("tools")
            # An unentitled caller is not a failure of the service, so it
            # leaves no record for the catalog to surface.
            if reason != "not_entitled":
                await self._registry.record_list_failure(
                    self._service_name, reason, subject
                )
            # An unlinked or unentitled caller, one whose link expired, or a PAT
            # caller who needs a Keycloak session to check a link, is an expected
            # state, not a fault.
            log = (
                logger.info
                if reason
                in ("not_linked", "expired", "not_entitled", "session_required")
                else logger.warning
            )
            log(
                "aggregator.service_list_failed",
                service=self._service_name,
                reason=reason,
                error=detail,
            )
            raise
        else:
            # A successful listing means the service has recovered from any
            # recorded service-wide failure, and this caller from their own
            # -- clear both so /v1/catalog and af_list_mcp_servers stop
            # reporting them.
            await self._registry.clear_list_failure(
                self._service_name, await self._caller_subject("tools")
            )
            if self._exclude_tools:
                self._warn_on_missing_exclude_tools(tools)
                tools = [t for t in tools if t.name not in self._exclude_tools]
            self._record_tool_routing(tools)
            return tools

    async def _list_tools_within_deadline(self) -> Sequence[Tool]:
        """Run fastmcp's upstream ``tools/list`` under this provider's listing deadline.

        The deadline wraps the whole attempt -- ``client_factory`` (list-time
        credential setup) as well as the backend round trip -- so a stalled
        Vault read counts the same as a stalled backend. Expiry cancels the
        attempt, which closes the backend client and its connection through
        the ``async with client`` inside ``ProxyProvider._list_tools``.
        ``Timeout.expired()`` distinguishes this deadline from a
        ``TimeoutError`` the attempt raised on its own.
        """
        deadline = asyncio.timeout(self._list_timeout_seconds)
        try:
            async with deadline:
                return await super()._list_tools()
        except TimeoutError as exc:
            if not deadline.expired():
                raise
            raise ListDeadlineExceededError(
                f"Service '{self._service_name}' did not list its tools within "
                f"{self._list_timeout_seconds:g}s."
            ) from exc

    def _record_tool_routing(self, tools: Sequence[Tool]) -> None:
        """Record how many of *tools* (one upstream listing, after ``exclude_tools``) this service's prefix can route -- onto the registry (ToolRouting) and the per-service advertised/routable gauges -- and warn once for the whole listing if any can't."""
        unroutable: tuple[str, ...] = ()
        if self._route_prefix is not None:
            # A listed tool that doesn't match the route prefix is
            # unreachable via _get_tool's short-circuit above, and
            # EntitlementMiddleware hides it from tools/list unless its name
            # happens to match another service's prefix -- warn rather than
            # filter, so the mismatch is on record instead of silently dead
            # on arrival.
            prefix = f"{self._route_prefix}_"
            unroutable = tuple(
                sorted(tool.name for tool in tools if not tool.name.startswith(prefix))
            )
            if unroutable:
                # One summary per upstream listing rather than one event per
                # tool: a backend rename makes every tool mismatch at once.
                logger.warning(
                    "aggregator.tool_prefix_mismatch",
                    service=self._service_name,
                    prefix=self._route_prefix,
                    count=len(unroutable),
                    sample=list(unroutable[:_PREFIX_MISMATCH_LOG_SAMPLE]),
                )
        routing = ToolRouting(
            service=self._service_name, advertised=len(tools), unroutable=unroutable
        )
        self._registry.record_tool_routing(routing)
        metrics.service_tools_advertised.labels(service=self._service_name).set(
            routing.advertised
        )
        metrics.service_tools_routable.labels(service=self._service_name).set(
            routing.routable
        )

    def _warn_on_missing_exclude_tools(self, tools: Sequence[Tool]) -> None:
        """Warn once per service (per process, for this provider instance) if a configured ``exclude_tools`` name never appears in *tools* -- the raw upstream listing, before filtering. Likely a typo (issue #173): an excluded name that never existed excludes nothing, silently. Only called from a genuine upstream fetch (``_list_tools_uncached``), never from a per-subject cache hit, so a persistently mistyped name doesn't spam a warning on every cached ``tools/list``."""
        if self._warned_missing_exclude_tools:
            return
        missing = self._exclude_tools - {t.name for t in tools}
        if missing:
            logger.warning(
                "aggregator.exclude_tools_not_found",
                service=self._service_name,
                tools=sorted(missing),
            )
            self._warned_missing_exclude_tools = True


class BackendProviders:
    """The ``_ObservableProxyProvider`` of every proxied backend, by service name.

    fastmcp wraps a namespaced provider in a private ``_WrappedProvider`` when
    it is added, so ``mcp.providers`` never holds our providers directly.
    ``_register_services`` records them here instead, and the invalidation
    helpers below reach the real objects through this holder.
    """

    def __init__(self) -> None:
        self._by_service: dict[str, _ObservableProxyProvider] = {}

    def replace(self, providers: dict[str, _ObservableProxyProvider]) -> None:
        """Make *providers* (keyed by ``ServiceSpec.name``) the recorded set."""
        self._by_service = providers

    def get(self, service_name: str) -> _ObservableProxyProvider:
        """Return the provider for *service_name*; ``KeyError`` if none is registered."""
        return self._by_service[service_name]

    def items(self) -> list[tuple[str, _ObservableProxyProvider]]:
        """Return every ``(service name, provider)`` pair."""
        return list(self._by_service.items())

    def values(self) -> list[_ObservableProxyProvider]:
        """Return every recorded provider."""
        return list(self._by_service.values())


class Aggregator(FastMCP):
    """The aggregator FastMCP instance, owning the ``BackendProviders`` its backends are recorded in.

    Owning the holder makes one holder per aggregator structural:
    ``_register_services`` records into it and callers read it from here. A
    caller that must hand the holder to something built before the aggregator
    (the cache invalidator, which the credential providers the aggregator
    needs depend on) creates it first and passes it in.
    """

    def __init__(
        self,
        *args: Any,
        backend_providers: BackendProviders | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.backend_providers = backend_providers or BackendProviders()


def invalidate_subject_cache(
    backend_providers: BackendProviders, subject: str, target: str | None = None
) -> None:
    """Drop *subject*'s cached listing entries (every kind: tools, resources, resource templates, prompts) across *backend_providers* -- one service (*target*) or every service.

    Called wherever a subject's linked identity changes (unlink, credential
    revocation, or a completed link -- see app.py's ``CredentialCache``
    construction)
    so a stale per-subject listing (``_ObservableProxyProvider.invalidate_subject``)
    is never served past that change. *target* narrows to the one
    ``ServiceSpec.name`` affected; omitted, every service's cache entry for
    *subject* is dropped.
    """
    for service_name, provider in backend_providers.items():
        if target is None or service_name == target:
            provider.invalidate_subject(subject)


def invalidate_all_subject_caches(backend_providers: BackendProviders) -> None:
    """Drop every subject's cached listing entries across all of *backend_providers* (see ``_ObservableProxyProvider.invalidate_all_subjects``)."""
    for provider in backend_providers.values():
        provider.invalidate_all_subjects()


def build_aggregator(
    registry: ServiceRegistry,
    settings: Settings,
    policy: EntitlementPolicy,
    credential_registry: CredentialRegistry,
    *,
    shared_state: SharedState,
    usage_store: UsageStore,
    lint_observations: LintObservationStore,
    metering: MeteringBackend,
    identity_providers: dict[str, CredentialProvider],
    identity_provider_configs: dict[str, IdentityProviderConfig],
    target_to_alias: dict[str, str],
    broker_token_issuer: BrokerTokenIssuer | None = None,
    job_credentials: JobCredentialGuide | None = None,
    backend_providers: BackendProviders | None = None,
    feedback: FeedbackService | None = None,
    user_search: UserSearch | None = None,
) -> Aggregator:
    """Construct a fully-wired aggregator FastMCP instance.

    Registers IdentityMiddleware first (so it runs outermost among these
    three and extracts the Principal before anything else sees the request),
    EntitlementMiddleware second (filters tools/list to what the Principal
    is entitled to), and AuthorizationMiddleware third (checks entitlement
    again for tools/call, since a filtered list is not an access-control
    boundary by itself, and audits every invocation) -- then adds one
    ProxyProvider per service in ``registry`` plus the broker-native af_*
    diagnostic tools (issue #153, see mcp/diagnostics.py). Namespacing
    follows ``ServiceSpec.apply_namespace`` -- services whose tools already
    self-prefix (e.g. rucio-mcp) opt out.

    fastmcp v4's ``FastMCP.__init__`` auto-appends a ``DereferenceRefsMiddleware``
    to ``self.middleware`` (default ``dereference_schemas=True``, before any
    of the three ``add_middleware`` calls below run), which technically wraps
    IdentityMiddleware from the outside -- "outermost among these three" above
    is not "outermost, full stop". Confirmed benign: that middleware
    implements only ``on_list_tools``/``on_list_resource_templates``, purely
    inlining ``$ref`` in the already-built response schema after
    ``call_next`` returns (for client SDKs, e.g. VS Code Copilot, that don't
    handle `$ref` themselves) -- it never touches identity extraction,
    routing, or any other request-side behavior, and ``AsgiAuthMiddleware``
    gates at the ASGI layer before any FastMCP middleware (this one
    included) runs at all. Left enabled rather than set
    ``dereference_schemas=False``: that client-compat behavior is worth
    keeping given it's a no-op for everything this docstring's ordering
    invariant actually cares about.

    *shared_state* backs ``policy.rate_limits``; *usage_store* answers af_usage; *lint_observations* is where
    the tool-listing lint's findings are recorded; *metering* carries each
    call's audit record to be measured and written. *identity_providers*/
    *identity_provider_configs*/*target_to_alias* feed
    af_list_identities/af_list_mcp_servers; they are required so a caller
    cannot silently publish an aggregator that reports nothing.
    *backend_providers* is the holder the proxied backends are recorded in;
    omitted, the aggregator creates its own. *user_search* names the people
    the af_triage_* feedback tools show; omitted, they show subjects only.
    """
    # instructions is the model-facing "dual enforcement" layer (re-review finding 6):
    # a platform preamble, the gateway's own agent_policy and a pointer to the
    # other services' policies in af_list_mcp_servers, surfaced to clients in
    # the MCP initialize response.
    mcp = Aggregator(
        name="af-mcp-aggregator",
        instructions=compose_agent_instructions(registry, job_credentials),
        backend_providers=backend_providers,
        # None keeps the SDK's per-process key (no broker_state_key); with one,
        # every replica seals request_state under the same key, so a portal
        # prompt issued by one pod can be answered at another.
        request_state_security=request_state_security(settings),
    )
    mcp.add_middleware(IdentityMiddleware())
    mcp.add_middleware(
        EntitlementMiddleware(registry, policy, lint_store=lint_observations)
    )
    mcp.add_middleware(
        AuthorizationMiddleware(
            registry,
            policy,
            shared_state=shared_state,
            metering=metering,
            lint_store=lint_observations,
            input_required_state=build_input_required_state(settings),
        )
    )
    mcp.add_middleware(OutputSchemaMiddleware())
    _register_services(
        mcp,
        registry,
        credential_registry,
        settings,
        policy,
        broker_token_issuer=broker_token_issuer,
        target_to_alias=target_to_alias,
        identity_provider_configs=identity_provider_configs,
    )
    register_diagnostic_tools(
        mcp,
        registry,
        policy,
        credential_registry,
        identity_providers,
        identity_provider_configs,
        target_to_alias,
        settings,
        shared_state,
        usage_store,
        job_credentials,
    )
    # Only when FEEDBACK_ENABLED: without a store there is nowhere to keep a
    # report, so the tools are not offered at all.
    if feedback is not None:
        names = (user_search or UserSearch(None)).display_names
        register_feedback_tools(mcp, feedback, settings, names)
    return mcp


def build_asgi_middleware(
    settings: Settings,
    pat_backend: TokenRegistryBackend | None,
    principal_cache: PrincipalCache | None,
    maintenance_mode_store: MaintenanceModeStore,
    http_client: httpx2.AsyncClient,
    policy: EntitlementPolicy,
) -> list[Middleware]:
    """Return the Starlette middleware specs that gate /mcp at the ASGI layer, outermost first.

    Enforces identity (issue #138/#144 step 1) and then maintenance mode for
    the aggregator's http_app -- pass this into ``FastMCP.http_app(middleware=...)``
    when mounting. The order is load-bearing: the maintenance gate reads the
    Principal the identity middleware stashes, so identity must wrap it.

    *pat_backend*/*principal_cache* being None means identity PATs are
    recognized by prefix on ``/mcp`` but always rejected (see
    ``mcp/middleware/identity_mw.py``'s ``AsgiAuthMiddleware``) -- a broker
    with no Keycloak admin service account configured (issue #144 step 2a).
    """
    return [
        Middleware(
            AsgiAuthMiddleware,
            settings=settings,
            pat_backend=pat_backend,
            principal_cache=principal_cache,
            http_client=http_client,
        ),
        Middleware(
            AsgiMaintenanceMiddleware,
            policy=policy,
            maintenance_mode_store=maintenance_mode_store,
        ),
    ]


def _register_services(
    mcp: Aggregator,
    registry: ServiceRegistry,
    credential_registry: CredentialRegistry,
    settings: Settings,
    policy: EntitlementPolicy,
    *,
    broker_token_issuer: BrokerTokenIssuer | None = None,
    target_to_alias: dict[str, str] | None = None,
    identity_provider_configs: dict[str, IdentityProviderConfig] | None = None,
) -> None:
    mcp.providers.clear()
    # mcp.providers.clear() above wipes every provider, including
    # mcp.local_provider (FastMCP.__init__ adds it there once, at
    # construction) -- re-add it immediately so the af_* diagnostic tools
    # (mcp/diagnostics.py's register_diagnostic_tools(), which registers
    # directly onto that same LocalProvider instance) stay reachable through
    # dispatch. Re-adding the same object never produces a duplicate entry:
    # the list was just cleared.
    mcp.add_provider(mcp.local_provider)
    providers: dict[str, _ObservableProxyProvider] = {}
    mcp.backend_providers.replace(providers)
    for spec in registry.all_services():
        if spec.builtin:
            # The builtin gateway service (issue #240) has no backend to
            # proxy: its af_* methods are the local tools
            # register_diagnostic_tools() puts on mcp.local_provider above,
            # so building a ProxyProvider (which would dial spec.url) is
            # both impossible and unnecessary.
            continue
        provider = _ObservableProxyProvider(
            spec.name,
            client_factory=_make_client_factory(
                spec,
                credential_registry,
                settings,
                policy,
                broker_token_issuer=broker_token_issuer,
                target_to_alias=target_to_alias,
                identity_provider_configs=identity_provider_configs,
            ),
            registry=registry,
            policy=policy,
            cache_ttl=spec.tools_cache_ttl,
            route_prefix=None if spec.apply_namespace else spec.prefix,
            exclude_tools=frozenset(spec.exclude_tools),
            list_timeout_seconds=settings.mcp_list_timeout_seconds,
        )
        namespace = spec.prefix if spec.apply_namespace else ""
        mcp.add_provider(provider, namespace=namespace)
        providers[spec.name] = provider
