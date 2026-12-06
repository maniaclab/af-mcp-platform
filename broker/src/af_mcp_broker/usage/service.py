"""The usage feature's one service layer (issue #609), shared by the ``/v1`` routes and the ``af_usage`` MCP tool.

Every method takes the authenticated ``Principal`` and applies its own
permission check, independently of any route dependency, so a new caller
of this layer cannot read another user's usage by forgetting one. A caller
reads their own usage by default; naming a subject, and the platform-wide
views behind the admin routes, need the ``admin`` permission (``is_admin``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from af_mcp_broker.authorization import ADMIN_PERMISSION, is_admin
from af_mcp_broker.usage.errors import UsageForbiddenError
from af_mcp_broker.usage.summary import build_usage_summary

if TYPE_CHECKING:
    from af_mcp_broker.authorization import EntitlementPolicy
    from af_mcp_broker.principal import Principal
    from af_mcp_broker.usage.store import (
        SubjectActivity,
        UsageActivityCounts,
        UsageStore,
    )
    from af_mcp_broker.usage.views import UsageResponse

# The longest trailing window, in UTC calendar days, a usage read may span:
# the bound ``GET /v1/usage`` and ``af_usage`` validate ``days`` against, and
# the window the admin user search reads activity over.
MAX_USAGE_WINDOW_DAYS = 365


class UsageService:
    """The usage reads, scoped by the calling principal."""

    def __init__(self, store: UsageStore, policy: EntitlementPolicy) -> None:
        self._store = store
        self._policy = policy

    async def summary(
        self, principal: Principal, subject: str | None, days: int
    ) -> UsageResponse:
        """Return *principal*'s own usage over the trailing *days*-day window, or *subject*'s for an admin.

        Naming a subject at all needs the admin permission, even when it is
        the caller's own: ``subject`` is an admin parameter, not a scope.
        """
        # The check runs before `subject` is used for anything below: done
        # after the effective subject is chosen, a non-admin's `subject`
        # would become a read oracle for other users' usage instead of
        # being refused.
        if subject is not None:
            self._require_admin(principal)
        effective_subject = subject if subject is not None else principal.subject
        return await build_usage_summary(self._store, effective_subject, days)

    async def subject_activity(
        self, principal: Principal, days: int
    ) -> list[SubjectActivity]:
        """Return each subject with usage in the trailing *days*-day window and when it was last seen (admin)."""
        self._require_admin(principal)
        return await self._store.list_subject_activity(days)

    async def activity_counts(
        self, principal: Principal, days: int
    ) -> UsageActivityCounts:
        """Return the distinct active subjects and calls per service over the trailing *days*-day window (admin)."""
        self._require_admin(principal)
        return await self._store.count_activity(days)

    def _require_admin(self, principal: Principal) -> None:
        """Refuse *principal* unless it holds the admin permission."""
        if not is_admin(principal, self._policy):
            raise UsageForbiddenError(ADMIN_PERMISSION)
