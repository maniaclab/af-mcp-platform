"""The maintenance-mode record."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class MaintenanceState:
    """The broker's maintenance-mode flag and who set it."""

    enabled: bool
    reason: str | None
    enabled_by: str | None  # admin subject
    enabled_at: float | None  # time.time()
