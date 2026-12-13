"""GET /v1/admin/usage/summary -- how many people use the platform; GET /v1/admin/usage/outcomes -- how their tool calls went.

Gated by ``require_admin_route`` (``platform:usage:read``). Aggregate counts only: the number of distinct
subjects with recorded usage and the calls per service, over a few trailing
windows. No subject, name or per-user figure is returned, so the response is
safe to copy into a report. Prometheus cannot answer this (its metrics carry
no subject label, by design), and the admin user search is capped by
``limit``, so it cannot either.

The outcome breakdown is per call, not per user: it groups every user's
tool calls in a window and lists the most frequent identical failures, to
investigate an error rate after the audit log lines are gone. Grouped by
subject it names users, so it is not for a report.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict

from af_mcp_broker.api.auth import require_admin_route
from af_mcp_broker.broker_state import get_broker_state
from af_mcp_broker.principal import Principal
from af_mcp_broker.usage.service import (
    MAX_OUTCOMES_ERROR_LIMIT,
    OUTCOMES_DESCRIPTION,
)
from af_mcp_broker.usage.store import (
    OutcomeGroupBy,  # noqa: TC001 -- FastAPI resolves query annotations at runtime
)
from af_mcp_broker.usage.views import UsageOutcomesResponse

if TYPE_CHECKING:
    from af_mcp_broker.usage import UsageService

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
    # Recorded calls (success and error) across every service.
    total_calls: int
    # Recorded calls (success and error) per service; a service with none is absent.
    calls_by_service: dict[str, int]
    # Distinct subjects per service; a subject using several services counts in each.
    users_by_service: dict[str, int]


class UsageSummaryResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    # The earliest UTC day with a recorded call; None while there is none.
    first_day: date | None
    windows: list[UsageWindowSummary]
    # The window spanning every record, from first_day through today; None
    # while there is none. Its length differs from the retention window because
    # usage folded into the daily rollup is kept past retention.
    all_records: UsageWindowSummary | None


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
        "recorded calls (success and error), in total and per service, with "
        "the distinct subjects per service. ``first_day`` is the earliest day "
        "with a record and ``all_records`` the window from it through today. "
        "No per-user data is returned. Counts come from the usage store, so they cover calls "
        "recorded since the store was created (the in-memory store loses "
        "them on restart); denied calls are not usage and are not counted."
    ),
)
async def get_usage_summary(
    request: Request,
    admin: Annotated[Principal, Depends(require_admin_route)],
) -> UsageSummaryResponse:
    state = get_broker_state(request)
    windows = [
        await _window_summary(state.usage, admin, days)
        for days in summary_windows(state.settings.usage_retention_days)
    ]
    first_day = await state.usage.first_activity_day(admin)
    all_records = None
    if first_day is not None:
        # Both ends are UTC calendar days, today inclusive (as the windows).
        all_records = await _window_summary(
            state.usage, admin, (datetime.now(tz=UTC).date() - first_day).days + 1
        )
    return UsageSummaryResponse(
        first_day=first_day, windows=windows, all_records=all_records
    )


async def _window_summary(
    usage: UsageService, admin: Principal, days: int
) -> UsageWindowSummary:
    counts = await usage.activity_counts(admin, days)
    return UsageWindowSummary(
        days=days,
        active_subjects=counts.active_subjects,
        total_calls=sum(counts.calls_by_service.values()),
        calls_by_service=counts.calls_by_service,
        users_by_service=counts.users_by_service,
    )


@router.get(
    "/outcomes",
    response_model=UsageOutcomesResponse,
    summary="Break down every user's tool-call outcomes over a window (admin)",
    description=OUTCOMES_DESCRIPTION,
)
async def get_usage_outcomes(
    request: Request,
    admin: Annotated[Principal, Depends(require_admin_route)],
    since: datetime | None = None,
    until: datetime | None = None,
    group_by: OutcomeGroupBy = "method",
    service: str | None = None,
    method: str | None = None,
    subject: str | None = None,
    error_limit: Annotated[int, Query(ge=1, le=MAX_OUTCOMES_ERROR_LIMIT)] = 20,
    *,
    include_error_free: bool = False,
) -> UsageOutcomesResponse:
    # An invalid window is refused inside the service; the app maps its
    # UsageWindowError onto a 422.
    return await get_broker_state(request).usage.outcomes(
        admin,
        since=since,
        until=until,
        group_by=group_by,
        service=service,
        method=method,
        subject=subject,
        error_limit=error_limit,
        include_error_free=include_error_free,
    )
