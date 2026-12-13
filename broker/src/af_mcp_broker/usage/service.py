"""The usage feature's one service layer (issue #609), shared by the ``/v1`` routes and the ``af_usage`` MCP tool.

Every method takes the authenticated ``Principal`` and applies its own
permission check, independently of any route dependency, so a new caller
of this layer cannot read another user's usage by forgetting one. A caller
reads their own usage by default; naming a subject, and the platform-wide
views behind the admin routes, need a platform permission: naming a subject
and the aggregate counts need ``platform:usage:read``, the user search's
activity list ``platform:users:read``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from af_mcp_broker.authorization import (
    PLATFORM_USAGE_READ,
    PLATFORM_USERS_READ,
    get_principal_permissions,
)
from af_mcp_broker.usage.errors import UsageForbiddenError, UsageWindowError
from af_mcp_broker.usage.store import UNCLASSIFIED_ERROR_CLASS, UsageOutcomeQuery
from af_mcp_broker.usage.summary import build_usage_summary
from af_mcp_broker.usage.views import outcomes_response

if TYPE_CHECKING:
    from datetime import date

    from af_mcp_broker.authorization import EntitlementPolicy
    from af_mcp_broker.principal import Principal
    from af_mcp_broker.usage.store import (
        OutcomeGroupBy,
        SubjectActivity,
        UsageActivityCounts,
        UsageStore,
    )
    from af_mcp_broker.usage.views import UsageOutcomesResponse, UsageResponse

# The longest trailing window, in UTC calendar days, a usage read may span:
# the bound ``GET /v1/usage`` and ``af_usage`` validate ``days`` against, and
# the window the admin user search reads activity over.
MAX_USAGE_WINDOW_DAYS = 365

# The outcome breakdown's default window, and the widest it may span. It
# reads per-call rows, which the rollup keeps for the retention window only,
# and with no subject filter it reads every user's: the bound keeps one
# admin read from scanning the whole table.
DEFAULT_OUTCOMES_WINDOW = timedelta(hours=24)
MAX_OUTCOMES_WINDOW = timedelta(days=31)
# The most failure groups (by fingerprint) an outcome breakdown may list.
MAX_OUTCOMES_ERROR_LIMIT = 100

# What the outcome breakdown answers, for GET /v1/admin/usage/outcomes and
# af_admin_tool_outcomes alike.
OUTCOMES_DESCRIPTION = (
    "Break down every user's recorded tool calls over the half-open window "
    "[since, until) -- ISO 8601; until defaults to now, since to 24 hours "
    f"before until; at most {MAX_OUTCOMES_WINDOW.days} days; a time without a "
    "zone is UTC. group_by chooses the groups: service, method (default), "
    "subject, hour (UTC, chronological) or error_class (a success groups under "
    f"'success', an error recorded without a class under "
    f"'{UNCLASSIFIED_ERROR_CLASS}'). Each group has its calls, errors, "
    "error_rate, distinct subjects and p50/p95/max duration_ms; groups are "
    "ordered by most errors, and groups without an error are left out unless "
    "include_error_free is true or group_by is hour (totals count every call "
    "either way). "
    "service, method and subject narrow the window to exact matches. "
    "top_errors lists the most frequent failures, at most error_limit of "
    "them, grouped by service, method, error_class and fingerprint: the error "
    "text with numbers, UUIDs, hex ids, addresses and quoted names replaced "
    "by placeholders (an HTTP status code is kept). Each has the most recent "
    "call's error text (truncated "
    "to 500 characters) and audit_id, its calls and distinct subjects, when "
    "it was first and last seen, and recurring: whether the same failure was "
    "recorded in the window of equal length before since. Only per-call "
    "records are read: calls older than the usage retention window are not "
    "included, and denied calls are not usage. Requires platform:usage:read."
)


class UsageService:
    """The usage reads, scoped by the calling principal."""

    def __init__(self, store: UsageStore, policy: EntitlementPolicy) -> None:
        self._store = store
        self._policy = policy

    async def summary(
        self, principal: Principal, subject: str | None, days: int
    ) -> UsageResponse:
        """Return *principal*'s own usage over the trailing *days*-day window, or *subject*'s for a holder of ``platform:usage:read``.

        Naming a subject at all needs the permission, even when it is the
        caller's own: ``subject`` is a platform parameter, not a scope.
        """
        # The check runs before `subject` is used for anything below: done
        # after the effective subject is chosen, an unprivileged `subject`
        # would become a read oracle for other users' usage instead of
        # being refused.
        if subject is not None:
            self._require(principal, PLATFORM_USAGE_READ)
        effective_subject = subject if subject is not None else principal.subject
        return await build_usage_summary(self._store, effective_subject, days)

    async def subject_activity(
        self, principal: Principal, days: int
    ) -> list[SubjectActivity]:
        """Return each subject with usage in the trailing *days*-day window and when it was last seen (``platform:users:read``)."""
        self._require(principal, PLATFORM_USERS_READ)
        return await self._store.list_subject_activity(days)

    async def activity_counts(
        self, principal: Principal, days: int
    ) -> UsageActivityCounts:
        """Return the distinct active subjects and calls per service over the trailing *days*-day window (``platform:usage:read``)."""
        self._require(principal, PLATFORM_USAGE_READ)
        return await self._store.count_activity(days)

    async def first_activity_day(self, principal: Principal) -> date | None:
        """Return the earliest UTC day with any recorded usage, or None when there is none (``platform:usage:read``)."""
        self._require(principal, PLATFORM_USAGE_READ)
        return await self._store.first_activity_day()

    async def outcomes(
        self,
        principal: Principal,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        group_by: OutcomeGroupBy = "method",
        service: str | None = None,
        method: str | None = None,
        subject: str | None = None,
        error_limit: int = 20,
        include_error_free: bool = False,
    ) -> UsageOutcomesResponse:
        """Return every subject's tool-call outcomes over ``[since, until)``, grouped, with the most frequent failures (``platform:usage:read``).

        ``until`` defaults to now and ``since`` to ``DEFAULT_OUTCOMES_WINDOW``
        before ``until``; a naive datetime is read as UTC. A window that is
        empty, backwards or wider than ``MAX_OUTCOMES_WINDOW`` is refused.
        Groups without an error are left out unless *include_error_free*, except
        under ``group_by="hour"``, which keeps every hour.
        """
        self._require(principal, PLATFORM_USAGE_READ)
        end = _as_utc(until) if until is not None else datetime.now(tz=UTC)
        start = _as_utc(since) if since is not None else end - DEFAULT_OUTCOMES_WINDOW
        if start >= end:
            msg = (
                f"since ({start.isoformat()}) must be before until ({end.isoformat()})."
            )
            raise UsageWindowError(msg)
        if end - start > MAX_OUTCOMES_WINDOW:
            msg = f"The window may span at most {MAX_OUTCOMES_WINDOW.days} days."
            raise UsageWindowError(msg)
        query = UsageOutcomeQuery(
            since=start,
            until=end,
            group_by=group_by,
            service=service,
            method=method,
            subject=subject,
            error_limit=error_limit,
        )
        return outcomes_response(
            query,
            await self._store.outcomes(query),
            include_error_free=include_error_free,
        )

    def _require(self, principal: Principal, permission: str) -> None:
        """Refuse *principal* unless it holds *permission*."""
        if permission not in get_principal_permissions(principal, self._policy):
            raise UsageForbiddenError(permission)


def _as_utc(moment: datetime) -> datetime:
    """*moment* as an aware UTC datetime; a naive one is taken to be UTC already."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)
