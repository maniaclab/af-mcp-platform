"""Test doubles for ``SharedState``."""

from __future__ import annotations

from af_mcp_broker.shared_state import (
    SharedState,
    SharedStateUnavailableError,
    WindowCount,
)


class DownSharedState(SharedState):
    """A store that is always unreachable."""

    async def incr_window(self, key: str, window_seconds: int) -> WindowCount:
        raise SharedStateUnavailableError("down")

    async def get_window(self, key: str) -> WindowCount | None:
        raise SharedStateUnavailableError("down")

    async def delete(self, key: str) -> None:
        raise SharedStateUnavailableError("down")

    async def get(self, key: str) -> str | None:
        raise SharedStateUnavailableError("down")

    async def set(self, key: str, value: str, ttl_seconds: float) -> None:
        raise SharedStateUnavailableError("down")

    async def publish(self, channel: str, message: str) -> None:
        raise SharedStateUnavailableError("down")

    def subscribe(self, channel: str):
        raise SharedStateUnavailableError("down")
