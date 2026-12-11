from __future__ import annotations

from af_mcp_broker.errors import BrokerError


class UsageError(BrokerError):
    """Base of the usage service's expected failures."""


class UsageForbiddenError(UsageError):
    """The caller lacks *permission*, which the usage it asked for requires.

    It carries the permission rather than a message: ``/v1`` words the 403
    the way every missing-permission refusal is worded, naming the groups
    that grant it.
    """

    def __init__(self, permission: str) -> None:
        super().__init__(f"This requires the {permission} permission.")
        self.permission = permission


class UsageWindowError(UsageError):
    """The time window asked for is empty, backwards, or wider than the read allows."""
