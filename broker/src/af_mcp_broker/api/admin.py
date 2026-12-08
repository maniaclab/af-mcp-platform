"""GET/POST /v1/admin/maintenance -- broker-wide maintenance mode.

GET carries no auth requirement at all (not even keycloak_dependency) so the
portal can show a maintenance banner to every visitor, including whoever is
currently blocked by it -- it must stay reachable precisely when everything
else is refusing traffic. Who enabled it (``enabled_by`` and the unixname and
email resolved from it) is personal data, so GET returns those fields only to
a caller whose optional bearer holds ``platform:maintenance:write``
(``optional_admin_route``); for everyone else they are null. POST requires
that permission (require_admin_route); enabled_by/enabled_at are stamped server-side, never taken
from the request body, so an admin can't misattribute a toggle to someone
else.

Zero-auth exposure: whatever an admin puts in ``reason`` is broadcast, in
plain text, to the unauthenticated internet -- anyone who can reach the
broker at all, no credential of any kind, gets it back verbatim from GET.
This is a strictly larger audience than ``maintenance.check_not_maintenance``'s
own "treat state.reason like a public status-page message" warning
contemplates, since every one of *that* function's callers has already
presented a valid JWT/PAT. See ``SetMaintenanceRequest.reason``'s field
description, which is the copy an admin actually sees while filling out the
POST body -- unlike a docstring on a function three hops away, it can't be
missed.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Annotated, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from af_mcp_broker import metrics
from af_mcp_broker.api.auth import optional_admin_route, require_admin_route
from af_mcp_broker.audit import AuditRecord, write_audit
from af_mcp_broker.broker_state import get_broker_state
from af_mcp_broker.logging import current_request_id
from af_mcp_broker.maintenance import (
    MaintenanceState,
    MaintenanceStateConflictError,
)
from af_mcp_broker.principal import Principal
from af_mcp_broker.principal_cache import PrincipalUnavailableError
from af_mcp_broker.service_registry import namespaced_tool_name

if TYPE_CHECKING:
    from af_mcp_broker.credmon.sync import CredmonSyncService
    from af_mcp_broker.lint_observations import (
        LintObservationStore,
        ServiceLintObservation,
    )

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])

_DISABLED_DEFAULT = MaintenanceState(
    enabled=False, reason=None, enabled_by=None, enabled_at=None
)


class MaintenanceStatusResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool
    reason: str | None
    # The enabling admin's Keycloak `sub`. GET returns it, and the three
    # fields resolved from it below, only to an admin caller; for anyone
    # else all four are None, since they identify a person.
    enabled_by: str | None
    enabled_at: float | None
    # Resolved from enabled_by via the principal cache -- same subject
    # you'd otherwise have to go look up yourself to know who actually
    # flipped the switch. For an admin caller, None/"" (never omitted) when
    # enabled_by is None or the subject can't currently be resolved (e.g. a
    # deleted user).
    enabled_by_unixname: str | None
    enabled_by_email: str | None
    # The platform's display name for enabled_by (DISPLAY_NAME_ATTRIBUTES).
    enabled_by_display_name: str | None


class SetMaintenanceRequest(BaseModel):
    enabled: bool
    reason: str | None = Field(
        default=None,
        description=(
            "Echoed back verbatim by GET /v1/admin/maintenance, which requires "
            "NO authentication at all -- this text is served to the "
            "unauthenticated internet, not merely to logged-in callers. Never "
            "put secrets or internal details in it."
        ),
    )


async def _resolve_enabled_by(
    request: Request, enabled_by: str | None
) -> tuple[str | None, str, str]:
    """Resolve ``enabled_by`` (a bare Keycloak subject) to unixname/email/display name for display.

    Resolved through the principal cache; a `None` subject or an unresolvable
    one (e.g. a deleted Keycloak user) degrades to ``(None, "", "")`` rather than failing
    the request; the raw ``enabled_by`` subject is always shown regardless.
    """
    if enabled_by is None:
        return None, "", ""
    principal_cache = get_broker_state(request).principal_cache
    if principal_cache is None:
        return None, "", ""
    try:
        attrs = await principal_cache.get(enabled_by)
    except PrincipalUnavailableError:
        return None, "", ""
    return attrs.unixname, attrs.email, attrs.display_name


@router.get(
    "/maintenance",
    response_model=MaintenanceStatusResponse,
    summary=(
        "Get the broker's maintenance-mode status (no auth required; "
        "who enabled it is admin-only)"
    ),
    description=(
        "Reflects the current maintenance-mode record with no authentication "
        "requirement at all, so the portal can render a maintenance banner "
        "for every visitor -- including whoever is currently blocked by it "
        "on every other /v1 route. enabled, reason and enabled_at are "
        "returned to every caller. enabled_by, enabled_by_unixname, "
        "enabled_by_email and enabled_by_display_name identify the admin who enabled it, so they are "
        "returned only when the request carries a valid bearer that holds "
        "the platform:maintenance:write permission, and are null otherwise; a "
        "missing, invalid or unprivileged bearer is never refused. Fails open (reports disabled) "
        "rather than 500ing if the backing store itself is unreachable, "
        "consistent with the rest of the maintenance-mode subsystem's "
        "fail-open behavior -- this route's whole point is to stay reachable "
        "when everything else is refusing traffic."
    ),
)
async def get_maintenance_status(
    request: Request,
    admin: Annotated[Principal | None, Depends(optional_admin_route)],
) -> MaintenanceStatusResponse:
    store = get_broker_state(request).maintenance_mode_store
    try:
        state = await store.get()
    except Exception:
        # Same event name/shape as maintenance.check_not_maintenance_or_fail_open's
        # store-unavailability handling: ERROR level with a traceback, plus
        # the same counter, so an operator's dashboard doesn't need a
        # second signal for this route's store outages. Fails open (looks
        # disabled) rather than 500ing -- this route's entire reason to
        # exist is staying reachable precisely when everything else is
        # refusing traffic, so surfacing the outage as a 500 here would be
        # exactly backwards.
        logger.exception("maintenance.store_unavailable")
        metrics.maintenance_store_unavailable_total.inc()
        state = _DISABLED_DEFAULT
    if admin is None:
        return MaintenanceStatusResponse(
            enabled=state.enabled,
            reason=state.reason,
            enabled_by=None,
            enabled_at=state.enabled_at,
            enabled_by_unixname=None,
            enabled_by_email=None,
            enabled_by_display_name=None,
        )
    unixname, email, display_name = await _resolve_enabled_by(request, state.enabled_by)
    return MaintenanceStatusResponse(
        enabled=state.enabled,
        reason=state.reason,
        enabled_by=state.enabled_by,
        enabled_at=state.enabled_at,
        enabled_by_unixname=unixname,
        enabled_by_email=email,
        enabled_by_display_name=display_name,
    )


@router.post(
    "/maintenance",
    response_model=MaintenanceStatusResponse,
    summary="Toggle maintenance mode (admin only)",
    description=(
        "Requires the platform:maintenance:write permission (403 otherwise). "
        "reason/enabled_by/enabled_at are all cleared to null when disabling "
        "-- enabled_by/enabled_at are stamped server-side from the caller's "
        "own principal and the current time, never taken from the request "
        "body, so an admin can't misattribute a toggle to someone else. On "
        "the Vault backend, a concurrent write from another admin can lose "
        "the compare-and-set race; that surfaces as 409 Conflict, and the "
        "caller should re-check GET /v1/admin/maintenance and retry."
    ),
)
async def set_maintenance_status(
    body: SetMaintenanceRequest,
    request: Request,
    principal: Annotated[Principal, Depends(require_admin_route)],
) -> MaintenanceStatusResponse:
    store = get_broker_state(request).maintenance_mode_store
    state = MaintenanceState(
        enabled=body.enabled,
        # Cleared to None on disable, same as enabled_by/enabled_at just
        # below -- otherwise an admin's disable-time reason text would
        # persist forever, unauthenticated (GET requires no auth at all),
        # until the next POST happened to overwrite it.
        reason=body.reason if body.enabled else None,
        enabled_by=principal.subject if body.enabled else None,
        enabled_at=time.time() if body.enabled else None,
    )
    # The Vault backend's set() does a read-then-CAS-write with no retry
    # loop (see VaultMaintenanceModeStore.set()'s docstring) -- silently
    # retrying an admin's explicit lockdown/unlock decision behind their
    # back could commit them to a choice made with stale knowledge of the
    # current state. 409 is the standard HTTP semantic for "someone else
    # changed this concurrently, please retry" (there's no other
    # precedent for this in the codebase to match), so surface it as
    # such rather than letting it become an unhandled 500.
    try:
        await store.set(state)
    except MaintenanceStateConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Another admin changed maintenance mode at the same "
                "time. Re-check GET /v1/admin/maintenance and retry."
            ),
        ) from exc
    # Written only after the store accepted the change: a toggle that
    # lost the compare-and-set race changed nothing and is not audited.
    action = "maintenance_enable" if body.enabled else "maintenance_disable"
    await write_audit(
        AuditRecord(
            subject=principal.subject,
            uid=principal.uid,
            permission=None,
            target="mcp-gateway",
            action=action,
            action_type="state_change",
            args_summary=f"enabled={body.enabled} reason={body.reason!r}",
            timestamp=time.time(),
            request_id=current_request_id(),
        )
    )
    logger.info(
        "maintenance.mode_changed",
        subject=principal.subject,
        enabled=body.enabled,
        reason=body.reason,
    )
    unixname, email, display_name = await _resolve_enabled_by(request, state.enabled_by)
    return MaintenanceStatusResponse(
        enabled=state.enabled,
        reason=state.reason,
        enabled_by=state.enabled_by,
        enabled_at=state.enabled_at,
        enabled_by_unixname=unixname,
        enabled_by_email=email,
        enabled_by_display_name=display_name,
    )


class AnnotationMismatchResponse(BaseModel):
    """One tool whose declared read_only_hint disagrees with policy.yaml's resolved action_type (issue #238 B.8).

    See service_registry.py's
    AnnotationMismatch, which this mirrors field-for-field.
    """

    model_config = ConfigDict(frozen=True)

    service: str
    tool: str
    declared_read_only_hint: bool
    resolved_action_type: str
    resolved_via: str
    permission: str


class LintServiceStatus(BaseModel):
    """When one service's tool listing was last linted, or None if no observation is on record."""

    model_config = ConfigDict(frozen=True)

    service: str
    # Epoch seconds. None means no observation is on record: either nobody has
    # listed the service within ``retention_seconds``, or the store lost it.
    last_observed: float | None


class AnnotationMismatchesResponse(BaseModel):
    """The annotation/policy mismatches on record, and which services that record covers."""

    model_config = ConfigDict(frozen=True)

    retention_seconds: float
    services: list[LintServiceStatus]
    mismatches: list[AnnotationMismatchResponse]


async def _lint_observations(request: Request) -> list[ServiceLintObservation | None]:
    """Each non-builtin service's last lint observation, in service-name order; None where there is none."""
    state = get_broker_state(request)
    names = sorted(
        s.name for s in state.service_registry.all_services() if not s.builtin
    )
    return [await state.lint_observations.get(name) for name in names]


def _lint_service_statuses(
    request: Request, observations: list[ServiceLintObservation | None]
) -> list[LintServiceStatus]:
    names = sorted(
        s.name
        for s in get_broker_state(request).service_registry.all_services()
        if not s.builtin
    )
    return [
        LintServiceStatus(service=name, last_observed=obs.observed_at if obs else None)
        for name, obs in zip(names, observations, strict=True)
    ]


@router.get(
    "/annotation-mismatches",
    response_model=AnnotationMismatchesResponse,
    summary="List tools whose declared annotations disagree with policy.yaml (admin only)",
    description=(
        "Every tool whose declared read_only_hint annotation disagrees with "
        "policy.yaml's resolved action_type, as observed the last time a "
        "caller listed that service's tools through /mcp on any replica -- "
        "this is a read of EntitlementMiddleware's own lint (mcp/middleware/"
        "entitlement_mw.py), recorded in the shared state store, not a "
        "second, separately-probed comparison. Visibility only: policy.yaml "
        "stays authoritative for actual enforcement (issue #238 B.8's "
        "'forward + lint' decision) -- a mismatch here means the "
        "hand-maintained policy glob and the backend's own declaration "
        "disagree, not that either side is necessarily wrong. 'services' "
        "says when each service was last observed; a service with "
        "last_observed null has no observation on record (nobody has listed "
        "it within 'retention_seconds'), so an empty 'mismatches' says "
        "nothing about it."
    ),
)
async def get_annotation_mismatches(
    request: Request,
    _principal: Annotated[Principal, Depends(require_admin_route)],
) -> AnnotationMismatchesResponse:
    observations = await _lint_observations(request)
    store: LintObservationStore = get_broker_state(request).lint_observations
    return AnnotationMismatchesResponse(
        retention_seconds=store.retention_seconds,
        services=_lint_service_statuses(request, observations),
        mismatches=[
            AnnotationMismatchResponse(
                service=m.service,
                tool=m.tool,
                declared_read_only_hint=m.declared_read_only_hint,
                resolved_action_type=m.resolved_action_type,
                resolved_via=m.resolved_via,
                permission=m.permission,
            )
            for obs in observations
            if obs is not None
            for m in sorted(obs.annotation_mismatches, key=lambda m: m.tool)
        ],
    )


class ToolMappingDriftResponse(BaseModel):
    """One service whose dict-form required_permission and advertised tools have drifted apart (issue #330).

    See service_registry.py's ToolMappingDrift, which this mirrors field-for-field.
    """

    model_config = ConfigDict(frozen=True)

    service: str
    prefix: str
    advertised: int
    routable: int
    unmapped: list[str]
    stale: list[str]
    unroutable: list[str]


class ComponentConflictResponse(BaseModel):
    """One resource URI, resource template or prompt name more than one service served when a caller tried to read it (issue #600).

    See lint_observations.py's ComponentConflict, which this mirrors field-for-field.
    """

    model_config = ConfigDict(frozen=True)

    method: str
    component: str
    services: list[str]
    observed_at: float


class ToolExclusionResponse(BaseModel):
    """One tool a service's ``exclude_tools`` turns off, and the reason callers are shown (issue #575)."""

    model_config = ConfigDict(frozen=True)

    service: str
    # Wire (namespaced) tool name, like the drift lists.
    tool: str
    reason: str


class ToolMappingDriftReport(BaseModel):
    """The tool-mapping drift on record, which services that record covers, the components more than one service serves, and every configured tool exclusion."""

    model_config = ConfigDict(frozen=True)

    retention_seconds: float
    services: list[LintServiceStatus]
    drift: list[ToolMappingDriftResponse]
    component_conflicts: list[ComponentConflictResponse]
    excluded_tools: list[ToolExclusionResponse]


@router.get(
    "/tool-mapping-drift",
    response_model=ToolMappingDriftReport,
    summary="List services whose tools and required_permission mapping have drifted (admin only)",
    description=(
        "Per service with a dict-form required_permission: 'unmapped' tools "
        "the backend advertises that have no entry and no __default__ (so "
        "they are implicitly disabled), and 'stale' keys the backend no "
        "longer advertises (typically a backend rename, which leaves every "
        "new tool unmapped). Per service of any form: 'unroutable' tools the "
        "backend advertises without the service's 'prefix' (an "
        "apply_namespace: false backend that renamed its tools), which no "
        "caller can reach; 'advertised'/'routable' count the listing with "
        "and without them. Names are wire (namespaced) tool names. Read "
        "from EntitlementMiddleware's own lint, as observed the last time a "
        "caller listed that service's tools through /mcp on any replica, "
        "recorded in the shared state store. 'services' says when each "
        "service was last observed; a service with last_observed null has no "
        "observation on record (nobody has listed it within "
        "'retention_seconds'), so an empty 'drift' says nothing about it. "
        "'component_conflicts' lists each resource URI, resource template "
        "(by its URI template) or prompt name that more than one service "
        "served when a caller tried to read it: the broker refuses that "
        "read. Recorded at the refused read on any replica, and dropped "
        "when none has been refused for 'retention_seconds'. "
        "'excluded_tools' lists every tool a service's exclude_tools turns "
        "off, by wire name, with the reason callers entitled to the service "
        "are shown; read from services.yaml, not observed. Visibility only."
    ),
)
async def get_tool_mapping_drift(
    request: Request,
    _principal: Annotated[Principal, Depends(require_admin_route)],
) -> ToolMappingDriftReport:
    observations = await _lint_observations(request)
    store: LintObservationStore = get_broker_state(request).lint_observations
    return ToolMappingDriftReport(
        retention_seconds=store.retention_seconds,
        services=_lint_service_statuses(request, observations),
        drift=[
            ToolMappingDriftResponse(
                service=obs.tool_mapping_drift.service,
                prefix=obs.tool_mapping_drift.prefix,
                advertised=obs.tool_mapping_drift.advertised,
                routable=obs.tool_mapping_drift.routable,
                unmapped=list(obs.tool_mapping_drift.unmapped),
                stale=list(obs.tool_mapping_drift.stale),
                unroutable=list(obs.tool_mapping_drift.unroutable),
            )
            for obs in observations
            if obs is not None and obs.tool_mapping_drift is not None
        ],
        component_conflicts=[
            ComponentConflictResponse(
                method=c.method,
                component=c.component,
                services=list(c.services),
                observed_at=c.observed_at,
            )
            for c in await store.component_conflicts()
        ],
        excluded_tools=sorted(
            (
                ToolExclusionResponse(
                    service=spec.name,
                    tool=namespaced_tool_name(spec, native),
                    reason=reason,
                )
                for spec in get_broker_state(request).service_registry.all_services()
                for native, reason in spec.exclude_tools.items()
            ),
            key=lambda e: (e.service, e.tool),
        ),
    )


# ---------------------------------------------------------------------------
# HTCondor credmon sync (docs/credmon.md)
# ---------------------------------------------------------------------------


class CredmonRunResponse(BaseModel):
    """The last credmon sync cycle, as recorded by whichever replica held the cycle lease (credmon/sync.py)."""

    model_config = ConfigDict(frozen=True)

    outcome: Literal["success", "partial", "failed"]
    trigger: Literal["timer", "manual"]
    holder: str
    started_at: float
    finished_at: float
    # Last 'success' or 'partial' cycle -- None until the first one; a
    # 'failed' cycle never moves it forward.
    last_success_at: float | None
    stored: dict[str, int]
    not_linked: dict[str, int]
    skipped_no_posix: dict[str, int]
    not_entitled: dict[str, int]
    failed: dict[str, int]
    removed: dict[str, int]
    errors: list[str]
    errors_truncated: int


class CredmonStatusResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool
    kinds: list[str]
    service_prefix: str
    interval_seconds: float | None
    last_run: CredmonRunResponse | None


def _credmon_sync(request: Request) -> CredmonSyncService | None:
    return get_broker_state(request).credmon_sync


@router.get(
    "/credmon",
    response_model=CredmonStatusResponse,
    summary="HTCondor credmon sync status (admin only)",
    description=(
        "Whether the credmon integration is enabled and the last sync "
        "cycle's outcome: per-kind counts of top tokens stored in credd, "
        "users skipped (identity not linked, no POSIX unixname, not entitled) "
        "and failed, credentials removed from credd, plus the first errors. "
        "Every replica serves the same record -- whoever ran the cycle (the "
        "credmon-sync job or a manual sync) wrote it."
    ),
)
async def get_credmon_status(
    request: Request,
    _principal: Annotated[Principal, Depends(require_admin_route)],
) -> CredmonStatusResponse:
    settings = get_broker_state(request).settings
    sync = _credmon_sync(request)
    if sync is None:
        return CredmonStatusResponse(
            enabled=False,
            kinds=[],
            service_prefix=settings.credmon_service_prefix,
            interval_seconds=None,
            last_run=None,
        )
    status_record = await sync.read_status()
    return CredmonStatusResponse(
        enabled=True,
        kinds=sync.kinds,
        service_prefix=settings.credmon_service_prefix,
        interval_seconds=sync.interval_seconds,
        last_run=CredmonRunResponse.model_validate(status_record)
        if status_record is not None
        else None,
    )


@router.post(
    "/credmon/sync",
    response_model=CredmonRunResponse,
    summary="Run an HTCondor credmon sync cycle now (admin only)",
    description=(
        "Runs one cycle immediately on the replica that receives the "
        "request, outside the credmon-sync job's schedule. 409 when the "
        "scheduled job or another replica holds the cycle lease (a cycle is "
        "already running)."
    ),
)
async def run_credmon_sync(
    request: Request,
    principal: Annotated[Principal, Depends(require_admin_route)],
) -> CredmonRunResponse:
    sync = _credmon_sync(request)
    if sync is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The HTCondor credmon integration is not enabled (CREDMON_ENABLED).",
        )
    logger.info("credmon_sync.manual_trigger", triggered_by=principal.subject)
    result = await sync.run("manual")
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A credmon sync cycle is already running (the scheduled job or another replica) -- retry shortly.",
        )
    return CredmonRunResponse.model_validate(result)
