from __future__ import annotations

from af_mcp_broker.errors import BrokerError


class TokenError(BrokerError):
    """Base of the token service's expected failures; ``detail`` is safe to show the caller."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class TokenNotFoundError(TokenError):
    """No PAT has this lookup id."""

    def __init__(self) -> None:
        super().__init__("Unknown token")


class TokenNotOwnedError(TokenError):
    """The PAT exists but belongs to another principal."""

    def __init__(self) -> None:
        super().__init__("Not your token")


class TokenGrantError(TokenError):
    """A permission PAT's grant names permissions the caller does not currently hold; *missing* lists them, sorted."""

    def __init__(self, missing: list[str]) -> None:
        super().__init__(
            "Cannot grant permissions you don't currently hold: " + ", ".join(missing)
        )
        self.missing = missing


class InvalidApprovalError(TokenError):
    """An MCP client approval on the consent screen is malformed: no permission, or an expiry out of range."""


class ClientAuthorizationNotFoundError(TokenError):
    """The principal has no stored approval of this MCP client."""

    def __init__(self) -> None:
        super().__init__("No authorization for this client")


class TokenNameConflictError(TokenError):
    """The requested name is already used by one of the caller's live PATs."""


class TokenStillActiveError(TokenError):
    """A row delete named a PAT that is neither revoked nor expired."""

    def __init__(self) -> None:
        super().__init__("Token is still active; revoke it before deleting it")


class TokenMintRateLimitedError(TokenError):
    """The caller hit the hourly PAT mint cap; *retry_after_seconds* is the wait."""

    def __init__(self, detail: str, *, retry_after_seconds: int) -> None:
        super().__init__(detail)
        self.retry_after_seconds = retry_after_seconds


class TokenPermissionRequiredError(TokenError):
    """The caller lacks *permission*, which the token view it asked for requires.

    It carries the permission rather than a fixed message: ``/v1`` words the
    403 the way every missing-permission refusal is worded, naming the
    groups that grant it.
    """

    def __init__(self, permission: str) -> None:
        super().__init__(f"This requires the {permission} permission.")
        self.permission = permission
