"""The maintenance-mode gate: who is blocked while maintenance mode is on.

``check_not_maintenance`` is the request-path enforcement gate that reads a
store; it is wired into /v1 (see ``api.maintenance_gate.require_not_in_maintenance``)
and /mcp (see ``mcp.middleware.maintenance_mw.AsgiMaintenanceMiddleware``). The
admin-facing endpoint to toggle the state is ``api/admin.py``'s
``POST /v1/admin/maintenance``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from af_mcp_broker import metrics
from af_mcp_broker.authorization import is_admin
from af_mcp_broker.maintenance.errors import MaintenanceModeError

if TYPE_CHECKING:
    from af_mcp_broker.authorization import EntitlementPolicy
    from af_mcp_broker.maintenance.store import MaintenanceModeStore
    from af_mcp_broker.principal import Principal

logger = structlog.get_logger(__name__)


async def check_not_maintenance(
    principal: Principal,
    policy: EntitlementPolicy,
    store: MaintenanceModeStore,
) -> None:
    """Raise ``MaintenanceModeError`` when maintenance mode is on and *principal* is not an admin.

    Called from /v1 (``api.maintenance_gate.require_not_in_maintenance``) and
    /mcp (``mcp.middleware.maintenance_mw.AsgiMaintenanceMiddleware``) right
    after a Principal is resolved (JWT or PAT) -- one gate, two call sites, so both
    credential types and both surfaces are covered uniformly.
    ``state.reason`` is echoed verbatim to every blocked caller across both
    /v1 and /mcp -- treat it like a public status-page message; never put
    secrets or internal details in it.

    Store-unavailability limitation: this function has no error handling
    around ``store.get()`` -- an outage there surfaces as an unclassified
    exception, not a clean 503 (see the admin-check comment below). Every
    caller of this function fails OPEN on that exception rather than
    treating it as "blocked": ``api.maintenance_gate.require_not_in_maintenance``'s
    docstring has the full reasoning and, importantly, the resulting
    limitation -- maintenance mode is a planned-maintenance convenience
    feature, not an incident-containment control, precisely because a
    store outage lets non-admins straight through rather than blocking
    them.
    """
    # Admin check runs before store.get() as a fail-safe, not just an
    # optimization: if the store backend itself is unreachable (a Vault or
    # Postgres outage), an admin must still be able to get through to fix
    # things. This function has no error handling around store.get() -- an
    # outage there surfaces as an unclassified exception, not a clean 503.
    if is_admin(principal, policy):
        return
    state = await store.get()
    if not state.enabled:
        return
    detail = "The broker is in maintenance mode."
    if state.reason:
        detail = f"{detail} Reason: {state.reason}"
    raise MaintenanceModeError(detail)


async def check_not_maintenance_or_fail_open(
    principal: Principal,
    policy: EntitlementPolicy,
    store: MaintenanceModeStore,
) -> MaintenanceModeError | None:
    """Run ``check_not_maintenance``, converting its store-unavailability fail-open behavior into a return value instead of a raise.

    Both call sites (/v1's ``api.maintenance_gate.require_not_in_maintenance``, a FastAPI
    dependency that raises to reject a request, and /mcp's
    ``AsgiMaintenanceMiddleware``, an ASGI middleware that builds its own error
    response) need the exact same "what to do when the store itself is
    unreachable" observability -- log at ERROR with a traceback and increment
    ``metrics.maintenance_store_unavailable_total`` -- but differ in how they
    actually deliver a block to the caller, which is why this returns the
    ``MaintenanceModeError`` to raise/send rather than raising or sending it
    directly. Returns ``None`` when the caller is not blocked, whether
    because maintenance mode is off, the caller is an admin, or the store
    was unreachable (fail open -- see ``check_not_maintenance``'s docstring
    for the full reasoning and the resulting limitation).
    """
    try:
        await check_not_maintenance(principal, policy, store)
    except MaintenanceModeError as exc:
        return exc
    except Exception:
        # .exception(), not .warning(): this is silently overriding an
        # admin's explicit security-relevant lockdown action for every
        # non-admin caller, not merely serving stale group data (contrast
        # principal_cache.py's refresh_failed_serving_stale, which stays at
        # .warning()) -- ERROR level with a full traceback, same idiom
        # identity.py already uses for _fetch_jwks's jwks_fetch_failed.
        logger.exception(
            "maintenance.store_unavailable",
            subject=principal.subject,
        )
        metrics.maintenance_store_unavailable_total.inc()
    return None
