"""GET /v1/admin/usage/summary -- how many people use the platform.

Gated by ``require_admin_route`` (``platform:usage:read``). Aggregate counts only: the number of distinct
subjects with recorded usage and the calls per service, over a few trailing
windows. No subject, name or per-user figure is returned, so the response is
safe to copy into a report. Prometheus cannot answer this (its metrics carry
no subject label, by design), and the admin user search is capped by
``limit``, so it cannot either.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from af_mcp_broker.api.auth import require_admin_route
from af_mcp_broker.broker_state import get_broker_state
from af_mcp_broker.principal import Principal

router = APIRouter(prefix="/admin/usage", tags=["admin"])

# Trailing windows every summary reports; usage_retention_days is added when
# it is set and not one of these.
SUMMARY_WINDOW_DAYS = (7, 30, 90)


class UsageWindowSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    # Trailing UTC calendar days, today inclusive (as GET /v1/usage).
    days: int
    # Distinct subjects with at least one recorded call in the window.
    active_subjects: int
    # Recorded calls (success and error) per service; a service with none is absent.
    calls_by_service: dict[str, int]


class UsageSummaryResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    windows: list[UsageWindowSummary]


def summary_windows(retention_days: int) -> list[int]:
    """Return the windows to report: the fixed ones, plus the retention window if it adds one."""
    windows = list(SUMMARY_WINDOW_DAYS)
    if retention_days > 0 and retention_days not in windows:
        windows.append(retention_days)
    return sorted(windows)


@router.get(
    "/summary",
    response_model=UsageSummaryResponse,
    summary="Count active users and calls per service (admin)",
    description=(
        "Aggregate platform usage over trailing windows of 7, 30 and 90 UTC "
        "calendar days (today inclusive), plus ``usage_retention_days`` when "
        "it is set and differs from those. Each window reports the number of "
        "distinct subjects with at least one recorded tool call, and the "
        "recorded calls (success and error) per service. No per-user data is "
        "returned. Counts come from the usage store, so they cover calls "
        "recorded since the store was created (the in-memory store loses "
        "them on restart); denied calls are not usage and are not counted."
    ),
)
async def get_usage_summary(
    request: Request,
    admin: Annotated[Principal, Depends(require_admin_route)],
) -> UsageSummaryResponse:
    state = get_broker_state(request)
    windows = []
    for days in summary_windows(state.settings.usage_retention_days):
        counts = await state.usage.activity_counts(admin, days)
        windows.append(
            UsageWindowSummary(
                days=days,
                active_subjects=counts.active_subjects,
                calls_by_service=counts.calls_by_service,
            )
        )
    return UsageSummaryResponse(windows=windows)
