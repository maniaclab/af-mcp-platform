from __future__ import annotations

import contextlib
import time
from typing import TYPE_CHECKING, Any

import mcp.types as mt
import structlog
from fastmcp.exceptions import AuthorizationError, ToolError
from fastmcp.prompts.base import InputRequiredPromptResult
from fastmcp.resources.base import InputRequiredResourceResult
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import InputRequiredToolResult
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_PARAMS
from opentelemetry.trace import SpanKind, Status, StatusCode

from af_mcp_broker import metrics
from af_mcp_broker.audit import AuditRecord, write_audit
from af_mcp_broker.authorization import (
    DISABLED_PERMISSION,
    EntitlementPolicy,
    check_entitlement,
    get_action_type,
    get_principal_permissions,
    groups_granting_any,
)
from af_mcp_broker.authorization.errors import ToolRateLimitError
from af_mcp_broker.authorization.rate_limit import check_rate_limits
from af_mcp_broker.backend_errors import (
    ERROR_CLASS_TOOL_REPORTED,
    ActionRequiredError,
    classify_backend_error,
    observe_backend_call,
)
from af_mcp_broker.logging import current_request_id
from af_mcp_broker.mcp.input_required import (
    InvalidInputRequiredStateError,
    PromptRoute,
    elicit_portal_action,
    input_required_result,
    prompt_route,
    without_continuation,
)
from af_mcp_broker.retry_after import (
    RateLimiter,
    log_rate_limited,
    retry_after_sentence,
)
from af_mcp_broker.service_registry import RATE_LIMITS_TOOL_NAME
from af_mcp_broker.service_status import visible_excluded_tools
from af_mcp_broker.shared_state import FallbackSharedState
from af_mcp_broker.tracing import (
    current_trace_id,
    get_tracer,
    parent_context_from_meta,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from fastmcp import Context, FastMCP
    from fastmcp.prompts.base import PromptResult
    from fastmcp.resources.base import ResourceResult
    from fastmcp.tools.base import ToolResult

    from af_mcp_broker.lint_observations import LintObservationStore
    from af_mcp_broker.mcp.input_required import InputRequiredState
    from af_mcp_broker.metering import MeteringBackend
    from af_mcp_broker.principal import Principal
    from af_mcp_broker.service_registry import ComponentKind, ServiceRegistry
    from af_mcp_broker.shared_state import SharedState

logger = structlog.get_logger(__name__)

# on_call_tool middleware: authorizes every tool call and audits it -- both
# concerns live in one middleware (rather than two separate ones) because
# audit must record a denial, and a denial never calls call_next; a
# downstream audit middleware wrapped *inside* this one would simply never
# run for a denied call. Runs after identity_mw/entitlement_mw (registered
# last, so innermost among the three) and before any credential is minted --
# credential resolution happens inside the aggregator's client_factory,
# which call_next only reaches once this middleware has already allowed the
# call through. On allow, this middleware also stamps request-scoped state
# (see the comment above set_state() below) telling that client_factory this
# is a genuine tools/call for a specific service, not a tools/list
# schema-cache refresh sharing the same factory.
#
# The decision is taken in-process, through the same authorization/
# functions the /v1 catalog routes use, so /mcp and the portal cannot
# disagree; no /v1 route takes this decision for an outside caller. The
# client_factory mints credentials through the credential providers
# directly: no /v1 route hands a minted credential to a caller.
#
# Tracing (observability roadmap PR D): this middleware also opens the
# broker's per-tool-call server span, enriched with identity/outcome
# attributes on every path (success/denied/unmapped/error) and stamped into
# each AuditRecord as the trace_id join key -- see the comment above the
# span below for why fastmcp 4.0.4's own tools/call span can't serve that
# role. Propagation invariant: inbound trace context (the SEP-414 ``_meta``
# traceparent) is parsed as a REMOTE PARENT and never forwarded verbatim;
# outbound context toward backend MCP servers is broker-generated -- the
# aggregator's fastmcp Client injects the broker's then-current span context
# into the outbound request's ``_meta``, never into HTTP headers (see
# aggregator.py's no-header-forwarding invariant). All of this no-ops when
# tracing is disabled (tracing.py installs no provider).


# resources/read and prompts/get (issue #600) take the same gate as
# tools/call: the owning service's permission, an audit record whatever the
# outcome, then call_next with authorized_call_target stamped. A URI or prompt
# name carries no service prefix (an apply_namespace: false backend serves its
# own URIs unchanged), so the owner is found through the server's own lookup:
# this middleware puts an empty set in request state under this key, and
# aggregator.py's _ObservableProxyProvider adds its service name to it when it
# resolves the component. The URI itself is never audited, logged or used as a
# metric label: a templated URI carries argument values.
COMPONENT_OWNERS_STATE = "component_owners"
RESOURCES_READ = "resources/read"
PROMPTS_GET = "prompts/get"
# Which dict-form required_permission key (__resource__ or __prompt__) can
# override the service's default permission for each method.
_COMPONENT_KIND: dict[str, ComponentKind] = {
    RESOURCES_READ: "resource",
    PROMPTS_GET: "prompt",
}


# The status of the refusal an outcome records on its audit record: what the
# same refusal is on /v1. No other outcome has one (see AuditRecord.status_code).
_OUTCOME_STATUS_CODES: dict[str, int] = {
    "denied": 403,
    "rate_limited": 429,
}


def _args_summary(arguments: Mapping[str, Any]) -> str:
    """Return the audit ``args_summary`` for *arguments*: up to ten argument names, never their values."""
    return ", ".join(f"{k}=..." for k in list(arguments.keys())[:10])


def _with_audit_id(message: str, audit_id: str) -> str:
    """Return *message* naming the call's *audit_id*, the id a caller cites to report this exact call (issue #587)."""
    return f"{message} (audit_id: {audit_id})"


def _permission_grant_field(principal: Principal) -> list[str] | None:
    """Sorted ``AuditRecord.permission_grant`` value for *principal* -- see that field's docstring for why a denied call needs this to tell "lacks it entirely" apart from "PAT is scoped away from it" (issue #144 step 4)."""
    if principal.permission_grant is None:
        return None
    return sorted(principal.permission_grant)


def _tool_result_error_text(result: ToolResult) -> str:
    """Best-effort error message for a ``ToolResult`` whose ``is_error`` is True.

    A tool that signals failure via the MCP ``isError`` result convention
    (rather than raising, which the except-block above already handles)
    never touches this middleware's try/except at all -- ``call_next``
    returns normally. Without this, such a call was audited as
    ``outcome="success"`` with the error text sitting undetected in
    ``result`` -- exactly how every rucio-mcp call redeeming an x509 proxy
    failing this way went unnoticed in the audit trail while the maintenance-
    gate bug on ``/credentials/x509/redeem`` was live. Falls back to a
    generic message when the content isn't plain text (e.g. no content
    blocks, or a non-text block) rather than raising out of an audit path.
    """
    for block in result.content or []:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text:
            return text
    return "tool call reported isError=true with no text content"


def _rate_limit_message(exc: ToolRateLimitError) -> str:
    """Return the tool-error text for a rate-limited call, with the same ``Retry-After`` seconds and ``retry_at`` timestamp every ``/v1`` 429 returns."""
    return (
        f"{exc}. {retry_after_sentence(exc.retry_after_seconds)} "
        f"Call {RATE_LIMITS_TOOL_NAME} to see all your limits and usage."
    )


def _record_invocation(service_name: str, tool_name: str, action_type: str) -> None:
    """Increment the tool-invocation counter.

    No identity label -- per-identity counting was deliberately dropped in
    favor of the audit log (``write_audit()`` above already records the
    same call with the caller's identity attached, at full fidelity and
    behind access control); see metrics.py's cardinality policy.
    """
    metrics.tool_invocations_total.labels(
        service=service_name, tool=tool_name, action_type=action_type
    ).inc()


class AuthorizationMiddleware(Middleware):
    def __init__(
        self,
        registry: ServiceRegistry,
        policy: EntitlementPolicy,
        *,
        shared_state: SharedState,
        metering: MeteringBackend,
        lint_store: LintObservationStore,
        input_required_state: InputRequiredState | None = None,
    ) -> None:
        self.registry = registry
        self.policy = policy
        # Where a component more than one service serves is recorded when a
        # read of it is refused, for the admin drift report (issue #600).
        self.lint_store = lint_store
        # Backs ``policy.rate_limits``; while the store is unreachable the
        # budgets are counted per replica instead. There is deliberately no
        # default store: counting in a private in-memory one would silently
        # make limits per replica.
        self.shared_state = FallbackSharedState(
            shared_state,
            component="tool_rate_limit",
            effect="tool rate limits are per-replica until the store recovers",
        )
        # Where success and error audit records go to be measured and written.
        self.metering = metering
        # Seals the request_state of a portal prompt (see input_required.py).
        # None means the broker cannot issue one, so every client gets the
        # plain error.
        self.input_required_state = input_required_state

    @staticmethod
    def _verify_retry_state(
        codec: InputRequiredState,
        token: str,
        subject: str,
        tool_name: str,
        service_name: str,
    ) -> None:
        """Refuse a portal retry whose request_state was issued for another principal, tool or service, or has expired.

        Same wire error the SDK's own request_state boundary uses, with the
        reason kept out of it. Only called when *codec* owns *token*.
        """
        try:
            codec.verify(token, subject=subject, tool=tool_name, service=service_name)
        except InvalidInputRequiredStateError as exc:
            logger.warning(
                "mcp.input_required_state_refused", tool=tool_name, reason=str(exc)
            )
            raise MCPError(
                code=INVALID_PARAMS,
                message="Invalid or expired requestState",
                data={"reason": "invalid_request_state"},
            ) from exc

    def _denial_message(self, permission: str | None, reason: str) -> str:
        """Return the error text for a permission denial: *reason* plus, when they exist, the groups granting *permission*.

        The groups let an assistant tell the user which membership to ask
        for instead of only "contact an administrator". They are built from
        the denied TOOL's own permission, so a per-tool required_permission
        names that tool's groups, not the service-wide union. A permission
        nobody can hold (DISABLED_PERMISSION, an unmapped tool) gets none: no
        group would fix it. The audit record keeps the bare *reason*.
        """
        message = f"Authorization denied: {reason}"
        if permission is None or permission == DISABLED_PERMISSION:
            return message
        groups = groups_granting_any(self.policy, {permission})
        if groups:
            return f"{message}. Granted by membership in: {', '.join(groups)}."
        return message

    @staticmethod
    async def _caller(
        context: MiddlewareContext[Any], what: str
    ) -> tuple[Context, Principal]:
        """Return the request's fastmcp context and principal, or fail closed for a *what* that has neither.

        identity_mw should always have set the principal by now; no audit
        record is written for a principal we don't have (mirrors
        entitlement_mw's identical defensive branch).
        """
        fastmcp_context = context.fastmcp_context
        principal = (
            await fastmcp_context.get_state("principal")
            if fastmcp_context is not None
            else None
        )
        if fastmcp_context is None or principal is None:
            raise AuthorizationError(f"No authenticated principal for this {what}")
        return fastmcp_context, principal

    @staticmethod
    def _audit_record(
        principal: Principal,
        *,
        permission: str | None,
        target: str,
        action: str,
        action_type: str,
        args_summary: str,
        outcome: str,
        **fields: Any,
    ) -> AuditRecord:
        """Build the audit record of one invocation by *principal*, stamped with the request's ids and the caller's token attribution."""
        return AuditRecord(
            subject=principal.subject,
            uid=principal.uid,
            permission=permission,
            target=target,
            action=action,
            action_type=action_type,
            args_summary=args_summary,
            timestamp=time.time(),
            request_id=current_request_id(),
            outcome=outcome,
            permission_grant=_permission_grant_field(principal),
            token_id=principal.token_id,
            trace_id=current_trace_id(),
            status_code=_OUTCOME_STATUS_CODES.get(outcome),
            **fields,
        )

    async def on_read_resource(
        self,
        context: MiddlewareContext[mt.ReadResourceRequestParams],
        call_next: CallNext[mt.ReadResourceRequestParams, ResourceResult],
    ) -> ResourceResult:
        uri = str(context.message.uri)

        async def _resolve(server: FastMCP) -> str | None:
            # fastmcp's own read order: a concrete resource, then a template.
            # A template is named by its URI template: the URI read through
            # it carries the caller's argument values.
            if await server.get_resource(uri) is not None:
                return uri
            template = await server.get_resource_template(uri)
            return None if template is None else template.uri_template

        return await self._gate_component(
            context, call_next, RESOURCES_READ, _resolve, args_summary=""
        )

    async def on_get_prompt(
        self,
        context: MiddlewareContext[mt.GetPromptRequestParams],
        call_next: CallNext[mt.GetPromptRequestParams, PromptResult],
    ) -> PromptResult:
        name = context.message.name

        async def _resolve(server: FastMCP) -> str | None:
            return None if await server.get_prompt(name) is None else name

        return await self._gate_component(
            context,
            call_next,
            PROMPTS_GET,
            _resolve,
            args_summary=_args_summary(context.message.arguments or {}),
        )

    async def _gate_component[MessageT, ResultT](
        self,
        context: MiddlewareContext[MessageT],
        call_next: CallNext[MessageT, ResultT],
        method: str,
        resolve: Callable[[FastMCP], Awaitable[str | None]],
        *,
        args_summary: str,
    ) -> ResultT:
        """Authorize and audit one ``resources/read`` or ``prompts/get`` (*method*) the way ``on_call_tool`` does a tool call (issue #600).

        *resolve* looks the component up through the server and returns its
        name for the admin report (a URI template for a template), or None;
        the providers that resolve it record their services as its owners.
        Nothing resolved: ``call_next`` answers with fastmcp's own not-found
        error, unaudited, as for a component that does not exist -- this
        covers a caller whose listing of the owning service is skipped (not
        linked, or holding none of its permissions). More than one owner:
        denied, since the caller cannot be checked against one service, and
        recorded in the lint store for GET /v1/admin/tool-mapping-drift. No
        backend owner: the gateway's own component. Otherwise the service's
        permission for the component's kind (``required_permission_for_component``:
        ``__resource__`` or ``__prompt__``, else the default) decides.
        Every resolved request is audited with *method* as its ``action``;
        the URI never is. Tool rate limits do not apply.
        """
        fastmcp_context, principal = await self._caller(context, method)
        owners: set[str] = set()
        await fastmcp_context.set_state(
            COMPONENT_OWNERS_STATE, owners, serializable=False
        )
        try:
            component = await resolve(fastmcp_context.fastmcp)
        finally:
            # call_next resolves again; nothing needs to record then.
            await fastmcp_context.set_state(
                COMPONENT_OWNERS_STATE, None, serializable=False
            )
        if component is None:
            return await call_next(context)

        if len(owners) > 1:
            services = sorted(owners)
            logger.warning(
                "mcp.component_owner_ambiguous", services=services, method=method
            )
            await self.lint_store.observe_component_conflict(
                method, component, services
            )
            reason = (
                "the requested component is served by more than one service: "
                + ", ".join(services)
            )
            record = self._audit_record(
                principal,
                permission="__ambiguous__",
                target=",".join(services),
                action=method,
                action_type="read",
                args_summary=args_summary,
                outcome="denied",
                error=reason,
            )
            await write_audit(record)
            raise AuthorizationError(
                _with_audit_id(f"Authorization denied: {reason}", record.audit_id)
            )

        if owners:
            (owner,) = owners
            service = self.registry.get(owner)
            if service is None:
                msg = f"component owner '{owner}' is not a registered service"
                raise RuntimeError(msg)
        else:
            service = self.registry.builtin_service()
        permission = self.registry.required_permission_for_component(
            service, _COMPONENT_KIND[method]
        )
        allow, reason = check_entitlement(
            principal, permission, service.name, self.policy
        )

        def _count(outcome: str) -> None:
            metrics.component_reads_total.labels(
                service=service.name, method=method, outcome=outcome
            ).inc()

        def _record(outcome: str, **fields: Any) -> AuditRecord:
            # A component read is a read whatever the permission's own
            # action type: it renders or returns content and changes nothing.
            return self._audit_record(
                principal,
                permission=permission,
                target=service.name,
                action=method,
                action_type="read",
                args_summary=args_summary,
                outcome=outcome,
                mcp_service=service.name,
                **fields,
            )

        if not allow:
            _count("denied")
            record = _record("denied", error=reason)
            await write_audit(record)
            raise AuthorizationError(
                _with_audit_id(
                    self._denial_message(permission, reason), record.audit_id
                )
            )

        # As for a tools/call: the client factory mints the caller's own
        # credential, with a friendly error when it is not linked, only for
        # an authorized request to this service. The gateway's own
        # components have no factory.
        if not service.builtin:
            await fastmcp_context.set_state(
                "authorized_call_target", service.name, serializable=False
            )
        started = time.perf_counter()
        try:
            result = await call_next(context)
        except Exception as exc:
            _count("error")
            await self.metering.submit(
                _record(
                    "error",
                    error=str(exc),
                    error_class=classify_backend_error(exc),
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                ),
                None,
            )
            raise
        duration_ms = (time.perf_counter() - started) * 1000.0
        # A backend that answers the read by asking the user for input has
        # not returned content yet, as for a tool's input-required leg; the
        # continuation is audited on its own.
        if isinstance(result, InputRequiredResourceResult | InputRequiredPromptResult):
            _count("input_required")
            await write_audit(_record("input_required", duration_ms=duration_ms))
            return result
        _count("success")
        # Not measured (result=None): the metering pipeline measures tool
        # results only.
        await self.metering.submit(
            _record("success", duration_ms=duration_ms),
            None,
        )
        return result

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        tool_name = context.message.name
        tool_args = context.message.arguments or {}

        fastmcp_context, principal = await self._caller(context, "tool call")

        # The broker's own af_* methods (issue #153) take this same path:
        # the prefix maps to the builtin gateway service (issue #240), whose
        # "__none__" permission passes check_entitlement for any
        # authenticated principal -- they must keep answering precisely when
        # a service or its credential provider is broken, and an entitlement
        # check against "__none__" touches neither. Unlike issue #153's
        # name-based bypass, the calls are audited and metered
        # (service=gateway_service) like everything else; the one builtin difference
        # is the authorized_call_target guard below.
        service = self.registry.get_by_tool_prefix(tool_name)
        args_summary = _args_summary(tool_args)

        # The broker's per-tool-call server span (OTel MCP semconv name
        # "tools/call <name>"). fastmcp 4.0.4 opens a span of the same name
        # itself, but only inside call_next (FastMCP.call_tool's core logic,
        # downstream of every middleware), so that one (a) never exists for
        # the denied/unmapped paths below, which raise before call_next, and
        # (b) is already closed when call_next returns -- unreachable from
        # here for the identity/outcome enrichment and for the trace_id the
        # audit records capture. This span wraps it instead: fastmcp's
        # becomes a child, and the inbound SEP-414 ``_meta`` traceparent --
        # parsed here as a remote parent, exactly what fastmcp's own
        # extractor would have done had no span been active yet -- still
        # chains the client's trace through. Exception recording is explicit
        # on the error path below (a denial raises through this block too,
        # but is a policy outcome, not a span error), hence the two disabled
        # flags. Payload privacy: tool arguments/results never become span
        # attributes -- same keys-only posture as args_summary above.
        with get_tracer().start_as_current_span(
            f"tools/call {tool_name}",
            context=parent_context_from_meta(context.message.meta),
            kind=SpanKind.SERVER,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            if span.is_recording():
                span.set_attributes(
                    {
                        "mcp.method.name": "tools/call",
                        "gen_ai.tool.name": tool_name,
                        # Semconv successor to enduser.id.
                        "user.id": principal.subject,
                    }
                )

            if service is None:
                # tool_name is client-supplied and matches no configured
                # service prefix here, so it must never become a label value
                # (unbounded cardinality) -- count it in the label-free
                # unmapped counter instead. See metrics.py's cardinality policy.
                metrics.tool_invocations_unmapped_total.inc()
                if span.is_recording():
                    # No af.service -- nothing mapped; mirror the audit
                    # record's "__unmapped__" permission sentinel instead.
                    span.set_attributes(
                        {
                            "af.permission": "__unmapped__",
                            "af.action_type": "read",
                            "af.outcome": "denied",
                        }
                    )
                record = self._audit_record(
                    principal,
                    permission="__unmapped__",
                    target=tool_name,
                    action=tool_name,
                    action_type="read",
                    args_summary=args_summary,
                    outcome="denied",
                    error=f"no service registered for tool '{tool_name}'",
                )
                await write_audit(record)
                raise AuthorizationError(
                    _with_audit_id(
                        f"No service registered for tool '{tool_name}'",
                        record.audit_id,
                    )
                )

            permission = self.registry.required_permission_for(tool_name, service)
            action_type = get_action_type(
                service.name,
                tool_name,
                permission,
                self.policy,
                declared=service.tool_action_types.get(tool_name),
            )
            allow, reason = check_entitlement(
                principal, permission, service.name, self.policy
            )
            if span.is_recording():
                span.set_attributes(
                    {"af.service": service.name, "af.action_type": action_type}
                )
                if permission is not None:
                    # None means the credential layer is the sole gate
                    # (issue #60) -- there is no permission name to record.
                    span.set_attribute("af.permission", permission)

            async def _audit_denial(error: str) -> AuditRecord:
                """Count, trace and audit a call refused before it runs; return the record whose audit_id the error cites."""
                # A denial is still an attempted invocation for the coarse
                # counters, plus its own isolated denied counter -- see
                # metrics.py's cardinality policy for why outcome isn't a label
                # on tool_invocations_total itself.
                _record_invocation(service.name, tool_name, action_type)
                metrics.tool_invocations_denied_total.labels(
                    service=service.name, action_type=action_type
                ).inc()
                span.set_attribute("af.outcome", "denied")
                record = self._audit_record(
                    principal,
                    permission=permission,
                    target=service.name,
                    action=tool_name,
                    action_type=action_type,
                    args_summary=args_summary,
                    mcp_service=service.name,
                    outcome="denied",
                    error=error,
                )
                await write_audit(record)
                return record

            # An excluded tool (issue #575) is answered with its reason, as a
            # tool error, to a caller who could see the service's tools --
            # before the per-tool denial, which a dict-form service's unmapped
            # exclusion would get for everyone. Any other caller falls
            # through to the denial below, so an exclusion never names a
            # tool of a service the caller cannot use.
            excluded_reason = next(
                (
                    excluded.reason
                    for excluded in visible_excluded_tools(
                        service, get_principal_permissions(principal, self.policy)
                    )
                    if excluded.name == tool_name
                ),
                None,
            )
            if excluded_reason is not None:
                record = await _audit_denial(
                    "tool is excluded by the service's exclude_tools"
                )
                raise ToolError(
                    _with_audit_id(
                        f"'{tool_name}' is excluded on this gateway and cannot "
                        f"be called: {excluded_reason}",
                        record.audit_id,
                    )
                )
            if not allow:
                record = await _audit_denial(reason)
                raise AuthorizationError(
                    _with_audit_id(
                        self._denial_message(permission, reason),
                        record.audit_id,
                    )
                )

            # A request_state this broker sealed means this is the retry of a
            # portal prompt it issued. Refuse an expired or misbound one before
            # anything runs; the SDK's transport sealing has already rejected
            # anything it did not mint, this checks what only the broker knows
            # (principal, tool, service). A state it did not seal is a
            # backend's own multi-round-trip continuation and passes through.
            retry_state = fastmcp_context.request_state
            codec = self.input_required_state
            is_portal_retry = False
            if (
                retry_state is not None
                and codec is not None
                and codec.owns(retry_state)
            ):
                is_portal_retry = True
                self._verify_retry_state(
                    codec, retry_state, principal.subject, tool_name, service.name
                )

            # After the entitlement check, so a caller refused above never
            # spends budget, and before any credential is minted or backend
            # contacted. A no-op without policy.rate_limits.
            try:
                if self.policy.rate_limits:
                    await check_rate_limits(
                        self.policy.rate_limits,
                        self.shared_state,
                        principal.subject,
                        tool_name,
                        action_type,
                    )
            except ToolRateLimitError as exc:
                _record_invocation(service.name, tool_name, action_type)
                metrics.tool_invocations_rate_limited_total.labels(
                    service=service.name, action_type=action_type
                ).inc()
                span.set_attribute("af.outcome", "rate_limited")
                log_rate_limited(
                    subject=principal.subject,
                    limiter=RateLimiter.TOOL_RATE_LIMIT,
                    rule=f"{exc.limit}/{exc.window_seconds}s",
                    retry_after_seconds=exc.retry_after_seconds,
                )
                record = self._audit_record(
                    principal,
                    permission=permission,
                    target=service.name,
                    action=tool_name,
                    action_type=action_type,
                    args_summary=args_summary,
                    mcp_service=service.name,
                    outcome="rate_limited",
                    error=str(exc),
                )
                await write_audit(record)
                raise ToolError(
                    _with_audit_id(_rate_limit_message(exc), record.audit_id)
                ) from exc

            if not service.builtin:
                # Warm this service's ProxyProvider tool-schema cache BEFORE
                # authorized_call_target is stamped below, while client_factory
                # still takes its safe, never-raising list-time branch (see that
                # branch's own docstring in aggregator.py). Without this, a cold
                # cache (first call ever, or after the cache's TTL expiry) makes
                # FastMCP.call_tool()'s own get_tool() resolution -- which runs
                # downstream of this middleware, so with authorized_call_target
                # already set -- trigger the SAME client_factory from inside
                # ProxyProvider._get_tool()'s cache-miss refresh, taking the
                # real/authorized branch instead and raising _require_linked's
                # friendly error there. AggregateProvider._get_tool() swallows
                # any non-NotFoundError exception from a per-provider lookup
                # (logs a warning, treats it as "this provider doesn't have the
                # tool"), so that friendly error never reaches the caller --
                # FastMCP.call_tool() instead raises a bare NotFoundError
                # ("Unknown tool"). Pre-warming here means the downstream
                # get_tool() finds a fresh cache and never calls client_factory
                # again during resolution -- only the real tool._run() does,
                # once authorized_call_target is set, where the friendly error
                # surfaces cleanly instead of being swallowed. See issue #311.
                # Best-effort: a genuine backend failure here (not a credential
                # problem, since this branch never raises for one) is silently
                # ignored -- the downstream resolution hits the same failure
                # through its own, already-handled path.
                with contextlib.suppress(Exception):
                    await fastmcp_context.fastmcp.get_tool(tool_name)

            # Signal to the aggregator's client_factory (aggregator.py) that this
            # in-flight request is a genuine, authorized tools/call targeting
            # this service -- credential minting is gated on this because
            # ProxyProvider shares the same client_factory for tools/list schema
            # caching (process-wide, up to 5 minutes, across all sessions), and
            # a factory invocation triggered by that cache refresh is otherwise
            # indistinguishable from one triggered by an actual call. Minting a
            # per-user credential during a shared schema listing would be both
            # wasteful and semantically wrong. Request-scoped state, so it never
            # leaks into a later, unrelated request. Never stamped for the
            # builtin gateway service: its methods are the FastMCP server's own
            # local tools -- no credential to mint, nothing to forward -- so
            # there is no client_factory for this signal to reach (issue #240).
            if not service.builtin:
                await fastmcp_context.set_state(
                    "authorized_call_target", service.name, serializable=False
                )

            async def _audit_input_required(error: str | None, duration: float) -> None:
                """Audit a leg answered by asking the user for input.

                Like a denied call it is not metered: no result was produced.
                """
                _record_invocation(service.name, tool_name, action_type)
                span.set_attribute("af.outcome", "input_required")
                await write_audit(
                    self._audit_record(
                        principal,
                        permission=permission,
                        target=service.name,
                        action=tool_name,
                        action_type=action_type,
                        args_summary=args_summary,
                        mcp_service=service.name,
                        outcome="input_required",
                        error=error,
                        duration_ms=duration * 1000.0,
                    )
                )

            # Wall time of everything downstream of authorization -- credential
            # resolution plus the backend call itself. Metered on the success and
            # error paths alike (an error still spent this long); denied/unmapped
            # calls above never executed anything, so their audit records carry
            # duration_ms=None.
            started = time.perf_counter()
            observed = observe_backend_call()
            try:
                # On a portal retry the continuation params are the broker's,
                # not the backend's, so the proxy must not relay them.
                with (
                    without_continuation()
                    if is_portal_retry
                    else contextlib.nullcontext()
                ):
                    try:
                        result = await call_next(context)
                    except ActionRequiredError as blocked:
                        # A handshake-era client that can elicit is asked now,
                        # and the call runs once more if the user says they
                        # acted. The block precedes any backend request, so
                        # re-running it repeats nothing. Still blocked the
                        # second time, the plain error propagates: one prompt
                        # per call.
                        if is_portal_retry or (
                            prompt_route(
                                fastmcp_context,
                                can_seal_state=self.input_required_state is not None,
                            )
                            is not PromptRoute.ELICIT
                            or not await elicit_portal_action(
                                fastmcp_context, blocked.prompt
                            )
                        ):
                            raise
                        result = await call_next(context)
            except Exception as exc:
                duration = time.perf_counter() - started
                # A call blocked on something only the user can do in the
                # portal is answered with a prompt when the client can take
                # one -- but never on a retry, so a user who confirmed without
                # acting gets the plain error instead of a second prompt.
                if (
                    isinstance(exc, ActionRequiredError)
                    and not is_portal_retry
                    and self.input_required_state is not None
                    and prompt_route(fastmcp_context, can_seal_state=True)
                    is PromptRoute.INPUT_REQUIRED
                ):
                    await _audit_input_required(str(exc), duration)
                    return input_required_result(
                        exc.prompt,
                        self.input_required_state.seal(
                            subject=principal.subject,
                            tool=tool_name,
                            service=service.name,
                        ),
                    )
                # An error downstream of authorization (credential resolution,
                # the service call itself) is still an attempted invocation --
                # authorization allowed it, so it's not a denial.
                _record_invocation(service.name, tool_name, action_type)
                metrics.tool_duration_seconds.labels(
                    service=service.name,
                    tool=tool_name,
                    action_type=action_type,
                    outcome="error",
                ).observe(duration)
                if span.is_recording():
                    span.set_attribute("af.outcome", "error")
                    span.record_exception(exc)
                    span.set_status(Status(StatusCode.ERROR, str(exc)))
                # Observability only (issue #216 A.3): tag whether this was a
                # known-transient connection drop vs a genuine backend/tool
                # error. Classification never alters the failure -- the
                # exception still propagates unchanged below. A builtin tool
                # runs in-process, so a plain ToolError it raises is its own
                # deliberate refusal (a bad argument, say): the in-process
                # counterpart of a backend's isError result, not a broken
                # backend.
                if service.builtin and type(exc) is ToolError:
                    error_class = ERROR_CLASS_TOOL_REPORTED
                else:
                    error_class = classify_backend_error(exc)
                metrics.tool_invocation_errors_total.labels(
                    service=service.name, error_class=error_class
                ).inc()
                # Routed through the metering pipeline (result=None -- an error
                # produced no result to measure) so the error response is not
                # held by audit I/O either.
                record = self._audit_record(
                    principal,
                    permission=permission,
                    target=service.name,
                    action=tool_name,
                    action_type=action_type,
                    args_summary=args_summary,
                    mcp_service=service.name,
                    outcome="error",
                    error=str(exc),
                    duration_ms=duration * 1000.0,
                    error_class=error_class,
                    upstream_status=observed.upstream_status,
                    backend_version=observed.backend_version,
                )
                await self.metering.submit(record, None)
                # Only a plain ToolError -- fastmcp's wrapping of a backend
                # failure, whose text reaches the caller -- is re-raised with
                # the audit_id. Subclasses (ActionRequiredError) carry a
                # contract of their own and anything else is not a
                # caller-facing message, so both propagate unchanged.
                if type(exc) is ToolError:
                    raise ToolError(_with_audit_id(str(exc), record.audit_id)) from exc
                raise
            duration = time.perf_counter() - started
            # A tool (or a backend) that answers this leg by asking the user
            # for input has not done its work yet, so the leg is neither a
            # success nor measured; the continuation is audited on its own.
            # error stays None: the ask's text can quote tool arguments.
            if isinstance(result, InputRequiredToolResult):
                await _audit_input_required(None, duration)
                return result
            _record_invocation(service.name, tool_name, action_type)
            metrics.tool_duration_seconds.labels(
                service=service.name,
                tool=tool_name,
                action_type=action_type,
                outcome="error" if result.is_error else "success",
            ).observe(duration)
            # A tool signaling failure via the MCP isError result convention
            # never raises -- call_next returned normally above -- so this is
            # the only place that class of failure is distinguishable from a
            # genuine success. outcome="error" here matches the except-block's
            # error path, but error_class is deliberately its own value
            # (ERROR_CLASS_TOOL_REPORTED, never classify_backend_error's
            # TRANSIENT/BACKEND) -- see that constant's docstring for why
            # collapsing "our own plumbing broke" and "a reachable tool
            # deliberately refused this call" into one bucket would have
            # cost the exact distinction that matters here. result_bytes/
            # result_tokens_est stay unmeasured (None) same as an exception's,
            # matching that path's "an error produced no result worth
            # measuring" reasoning even though a result object technically
            # exists here.
            if result.is_error:
                metrics.tool_invocation_errors_total.labels(
                    service=service.name, error_class=ERROR_CLASS_TOOL_REPORTED
                ).inc()
                span.set_attribute("af.outcome", "error")
                error_text = _tool_result_error_text(result)
                if span.is_recording():
                    span.set_status(Status(StatusCode.ERROR, error_text))
                record = self._audit_record(
                    principal,
                    permission=permission,
                    target=service.name,
                    action=tool_name,
                    action_type=action_type,
                    args_summary=args_summary,
                    mcp_service=service.name,
                    outcome="error",
                    error=error_text,
                    duration_ms=duration * 1000.0,
                    error_class=ERROR_CLASS_TOOL_REPORTED,
                    backend_version=observed.backend_version,
                )
                await self.metering.submit(record, None)
                # Appended after the audit text was read, so the record's
                # error stays the backend's own words.
                result.content.append(
                    mt.TextContent(type="text", text=f"(audit_id: {record.audit_id})")
                )
                return result
            span.set_attribute("af.outcome", "success")
            # The result measurement -- wire bytes and estimated context
            # tokens per content type; see measure_tool_result's docstring for
            # exactly what is counted -- happens on the metering
            # pipeline's background worker (metering.py), never here:
            # serializing and tokenizing a large result can cost tens of ms,
            # and the tool call must not wait on it (nor on the audit write).
            # The record is handed over with result_bytes/result_tokens_est
            # still None for the worker to fill. Success path only: an error
            # produced no result to measure (result=None above).
            await self.metering.submit(
                self._audit_record(
                    principal,
                    permission=permission,
                    target=service.name,
                    action=tool_name,
                    action_type=action_type,
                    args_summary=args_summary,
                    mcp_service=service.name,
                    outcome="success",
                    duration_ms=duration * 1000.0,
                    backend_version=observed.backend_version,
                ),
                result,
            )
            return result
