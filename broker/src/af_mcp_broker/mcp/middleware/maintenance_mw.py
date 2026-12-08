from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import status

from af_mcp_broker.maintenance.service import check_not_maintenance_or_fail_open
from af_mcp_broker.mcp.middleware.identity_mw import send_error

if TYPE_CHECKING:
    from starlette.types import Receive, Scope, Send

    from af_mcp_broker.authorization import EntitlementPolicy
    from af_mcp_broker.maintenance import MaintenanceModeStore


class AsgiMaintenanceMiddleware:
    """Turns non-admin callers away with a 503 while maintenance mode is on, at the ASGI layer, in front of the /mcp aggregator's whole http_app.

    Must sit *inside* ``identity_mw.AsgiAuthMiddleware``: the gate needs the
    resolved Principal (is the caller an admin?), which AsgiAuthMiddleware
    stashes on ``scope["state"]["principal"]`` once it has authenticated the
    request. A caller who cannot be authenticated therefore gets that
    middleware's 401, never this one's 503. Mirrors /v1's
    ``api.maintenance_gate.require_not_in_maintenance``, including its
    fail-open behavior when the maintenance store is unreachable (see
    ``maintenance.check_not_maintenance_or_fail_open``'s docstring for the
    full reasoning and the resulting limitation -- that function is also
    where the fail-open logging/counting shared with /v1 lives).

    """

    def __init__(
        self,
        app: Any,
        policy: EntitlementPolicy,
        maintenance_mode_store: MaintenanceModeStore,
    ) -> None:
        self.app = app
        self._policy = policy
        self._maintenance_mode_store = maintenance_mode_store

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        principal = scope.get("state", {}).get("principal")
        if principal is None:
            # AsgiAuthMiddleware always runs first and never calls inward
            # without stashing a validated Principal; reaching here means
            # this middleware was installed outside it. Fail closed with an
            # uncaught error (a 500) rather than waving the request through.
            raise RuntimeError(
                "AsgiMaintenanceMiddleware requires AsgiAuthMiddleware to run first"
            )

        maintenance_exc = await check_not_maintenance_or_fail_open(
            principal, self._policy, self._maintenance_mode_store
        )
        if maintenance_exc is not None:
            await send_error(
                scope,
                receive,
                send,
                status.HTTP_503_SERVICE_UNAVAILABLE,
                str(maintenance_exc.detail),
            )
            return

        await self.app(scope, receive, send)
