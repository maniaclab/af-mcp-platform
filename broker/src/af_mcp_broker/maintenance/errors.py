"""Errors raised by the maintenance-mode store and gate."""

from __future__ import annotations

from af_mcp_broker.errors import BrokerError


class MaintenanceStateConflictError(BrokerError):
    """Raised by ``MaintenanceModeStore.set`` when a concurrent writer already changed the state."""


class MaintenanceModeError(BrokerError):
    """Raised by ``check_not_maintenance`` when maintenance mode blocks the caller.

    *detail* is the client-visible message, including the operator's reason.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail
