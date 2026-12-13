"""Usage response models, shared by the ``/v1`` usage routes and the MCP usage tools.

``summary.py`` builds the per-user summary from the store's aggregates and
``outcomes_response`` the admin outcome breakdown; ``service.py`` returns
them to both surfaces.
"""

from __future__ import annotations

# Runtime imports (not TYPE_CHECKING): pydantic must resolve UsageByDay.date's
# and the outcome views' datetime annotations when the model classes are built.
from datetime import date, datetime  # noqa: TC003
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from af_mcp_broker.usage.store import UsageOutcomeQuery, UsageOutcomes


class UsageTotals(BaseModel):
    model_config = ConfigDict(frozen=True)

    calls: int
    errors: int
    duration_ms: float
    result_bytes: int
    result_tokens_est: int


class UsageByService(BaseModel):
    model_config = ConfigDict(frozen=True)

    service: str
    calls: int
    errors: int
    result_bytes: int
    result_tokens_est: int


class UsageByDay(BaseModel):
    model_config = ConfigDict(frozen=True)

    date: date
    calls: int
    result_tokens_est: int


class UsageByContentType(BaseModel):
    """One MCP content type's share of the window's tool results.

    ``content_type`` is an open set (``text``, ``image``, ``audio``,
    ``resource``, ``resource_link``, ``structured``, and whatever MCP adds).
    Calls recorded without a breakdown appear in ``totals`` but in no entry
    here, so the entries can sum to less than ``totals``.
    """

    model_config = ConfigDict(frozen=True)

    content_type: str
    blocks: int
    bytes: int
    tokens_est: int


class UsageResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    subject: str
    window_days: int
    totals: UsageTotals
    by_service: list[UsageByService]
    by_day: list[UsageByDay]
    by_content_type: list[UsageByContentType]


class OutcomeTotals(BaseModel):
    model_config = ConfigDict(frozen=True)

    calls: int
    errors: int


class OutcomeGroupView(BaseModel):
    """One group of calls. Durations are over the calls that measured one; null when none did."""

    model_config = ConfigDict(frozen=True)

    key: str
    calls: int
    errors: int
    # errors / calls.
    error_rate: float
    # Distinct callers.
    subjects: int
    p50_duration_ms: float | None
    p95_duration_ms: float | None
    max_duration_ms: float | None


class ErrorGroupView(BaseModel):
    """Failures sharing service, method, error class and error fingerprint (see ``UsageErrorGroup``)."""

    model_config = ConfigDict(frozen=True)

    service: str
    method: str
    error_class: str | None
    # The error text with its variable parts replaced (usage/fingerprint.py).
    fingerprint: str | None
    # The most recent call's error text (truncated), and its audit_id.
    error: str | None
    audit_id: str
    calls: int
    # Distinct callers.
    subjects: int
    first_seen: datetime
    last_seen: datetime
    # Whether the same failure was recorded in the window of equal length
    # before ``since``.
    recurring: bool


class UsageOutcomesResponse(BaseModel):
    """Tool-call outcomes over ``[since, until)``, shared by ``GET /v1/admin/usage/outcomes`` and ``af_admin_tool_outcomes``."""

    model_config = ConfigDict(frozen=True)

    since: datetime
    until: datetime
    group_by: str
    # The filters applied; null when not narrowed.
    service: str | None
    method: str | None
    subject: str | None
    totals: OutcomeTotals
    groups: list[OutcomeGroupView]
    top_errors: list[ErrorGroupView]


def outcomes_response(
    query: UsageOutcomeQuery, outcomes: UsageOutcomes, *, include_error_free: bool
) -> UsageOutcomesResponse:
    """Build the response for *outcomes*, read with *query*.

    ``totals`` counts every call; ``groups`` leaves out the groups without an
    error unless *include_error_free*, except under ``group_by="hour"``, which
    keeps every hour.
    """
    return UsageOutcomesResponse(
        since=query.since,
        until=query.until,
        group_by=query.group_by,
        service=query.service,
        method=query.method,
        subject=query.subject,
        totals=OutcomeTotals(
            calls=sum(g.calls for g in outcomes.groups),
            errors=sum(g.errors for g in outcomes.groups),
        ),
        groups=[
            OutcomeGroupView(
                key=g.key,
                calls=g.calls,
                errors=g.errors,
                error_rate=g.errors / g.calls,
                subjects=g.subjects,
                p50_duration_ms=g.p50_duration_ms,
                p95_duration_ms=g.p95_duration_ms,
                max_duration_ms=g.max_duration_ms,
            )
            for g in outcomes.groups
            # The hourly series keeps every hour: one without an error still
            # says how busy the gateway was.
            if include_error_free or g.errors or query.group_by == "hour"
        ],
        top_errors=[
            ErrorGroupView(
                service=e.service,
                method=e.method,
                error_class=e.error_class,
                fingerprint=e.fingerprint,
                error=e.error,
                audit_id=e.audit_id,
                calls=e.calls,
                subjects=e.subjects,
                first_seen=e.first_seen,
                last_seen=e.last_seen,
                recurring=e.recurring,
            )
            for e in outcomes.top_errors
        ],
    )
