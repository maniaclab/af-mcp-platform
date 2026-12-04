"""The feedback inbox's one service layer (issue #587), shared by the MCP tools and the /v1 routes.

Every function takes the authenticated ``Principal`` and derives the scope
from it; no argument names the acting user. The user functions reach only
the store's ``*_own_*`` methods, keyed by ``principal.subject``. Every
function checks its permission itself (``report_feedback`` for the user
functions, ``manage_feedback`` for the triage ones), even though the gateway
already checks it on ``/mcp``, so a new caller of this layer cannot skip the
check by forgetting a dependency.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from af_mcp_broker.authorization import get_principal_permissions
from af_mcp_broker.errors import require
from af_mcp_broker.feedback.errors import (
    FeedbackForbiddenError,
    FeedbackNotFoundError,
    FeedbackValidationError,
)
from af_mcp_broker.feedback.models import (
    CATEGORIES,
    MAX_LIST_LIMIT,
    STATUSES,
    validate_followup_body,
)
from af_mcp_broker.feedback.store import parse_report_id

if TYPE_CHECKING:
    from af_mcp_broker.authorization import EntitlementPolicy
    from af_mcp_broker.feedback.models import (
        FeedbackDraft,
        FeedbackReport,
        TriageUpdate,
    )
    from af_mcp_broker.feedback.store import PostgresFeedbackStore
    from af_mcp_broker.principal import Principal

REPORT_FEEDBACK_PERMISSION = "report_feedback"
MANAGE_FEEDBACK_PERMISSION = "manage_feedback"


def _check_page(limit: int, offset: int) -> None:
    if not 1 <= limit <= MAX_LIST_LIMIT:
        raise FeedbackValidationError(f"limit must be between 1 and {MAX_LIST_LIMIT}.")
    if offset < 0:
        raise FeedbackValidationError("offset must not be negative.")


def _check_filter(value: str | None, allowed: frozenset[str], name: str) -> None:
    if value is not None and value not in allowed:
        raise FeedbackValidationError(
            f"Unknown {name} '{value}'; use one of {', '.join(sorted(allowed))}."
        )


def _reporter_view(report: FeedbackReport) -> FeedbackReport:
    """Drop what only feedback managers see: the classification and the history (internal notes never leave the store on this path)."""
    return replace(report, classification=None, history=())


class FeedbackService:
    """The feedback inbox's operations, scoped by the calling principal."""

    def __init__(
        self,
        store: PostgresFeedbackStore,
        policy: EntitlementPolicy,
        *,
        broker_version: str,
        service_names: frozenset[str],
    ) -> None:
        self._store = store
        self._policy = policy
        self._broker_version = broker_version
        # The registry is fixed at boot, so the names a report may cite are too.
        self._service_names = service_names

    @property
    def broker_version(self) -> str:
        """The version every report records; the confirmation prompt shows it too."""
        return self._broker_version

    # -- the reporter's own reports ------------------------------------------

    async def submit(
        self, principal: Principal, draft: FeedbackDraft
    ) -> FeedbackReport:
        """Store *draft* as a report owned by *principal*; a repeated idempotency key returns the first report."""
        self._require(principal, REPORT_FEEDBACK_PERMISSION)
        draft.validate()
        if draft.service is not None and draft.service not in self._service_names:
            raise FeedbackValidationError(
                f"Unknown service '{draft.service}'; use a service name from "
                "af_list_mcp_servers, or leave it out."
            )
        context: dict[str, str] = {"broker_version": self._broker_version}
        if draft.client_name:
            context["client_name"] = draft.client_name
        report_id = await self._store.insert_report(
            reporter_subject=principal.subject,
            category=draft.category,
            service=draft.service,
            summary=draft.summary,
            details=draft.details,
            audit_ids=draft.audit_ids,
            context=context,
            idempotency_key=draft.idempotency_key,
        )
        return await self._own_report(principal, report_id)

    async def get_own(self, principal: Principal, report_id: str) -> FeedbackReport:
        """Return one of *principal*'s reports; another user's report is not found."""
        self._require(principal, REPORT_FEEDBACK_PERMISSION)
        return await self._own_report(principal, report_id)

    async def _own_report(self, principal: Principal, report_id: str) -> FeedbackReport:
        parsed = parse_report_id(report_id)
        report = (
            await self._store.fetch_own_report(parsed, principal.subject)
            if parsed is not None
            else None
        )
        if report is None:
            raise FeedbackNotFoundError
        return _reporter_view(report)

    async def list_own(
        self,
        principal: Principal,
        *,
        status: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[FeedbackReport]:
        """Return *principal*'s reports, newest first."""
        self._require(principal, REPORT_FEEDBACK_PERMISSION)
        _check_filter(status, STATUSES, "status")
        _check_page(limit, offset)
        reports = await self._store.list_own_reports(
            principal.subject, status=status, limit=limit, offset=offset
        )
        return [_reporter_view(report) for report in reports]

    async def add_own_followup(
        self, principal: Principal, report_id: str, body: str
    ) -> FeedbackReport:
        """Append a follow-up to one of *principal*'s reports."""
        self._require(principal, REPORT_FEEDBACK_PERMISSION)
        validate_followup_body(body)
        # Ownership first; a report never changes owner, so the append below
        # needs no scope of its own.
        await self._own_report(principal, report_id)
        await self._store.append_followup(
            require(parse_report_id(report_id), "get_own accepted the report id"),
            author_subject=principal.subject,
            author_role="reporter",
            body=body,
            internal=False,
        )
        return await self._own_report(principal, report_id)

    def _require(self, principal: Principal, permission: str) -> None:
        """Refuse *principal* unless its current groups (narrowed by a PAT's grant) hold *permission*."""
        if permission not in get_principal_permissions(principal, self._policy):
            raise FeedbackForbiddenError(f"This requires the {permission} permission.")

    # -- feedback managers --------------------------------------------------

    async def triage_get(self, principal: Principal, report_id: str) -> FeedbackReport:
        """Return any report, with internal notes and history."""
        self._require(principal, MANAGE_FEEDBACK_PERMISSION)
        parsed = parse_report_id(report_id)
        report = (
            await self._store.fetch_any_report(parsed) if parsed is not None else None
        )
        if report is None:
            raise FeedbackNotFoundError
        return report

    async def triage_list(
        self,
        principal: Principal,
        *,
        status: str | None = None,
        category: str | None = None,
        service: str | None = None,
        reporter: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[FeedbackReport]:
        """Return every user's reports, newest first; *reporter* only narrows the list."""
        self._require(principal, MANAGE_FEEDBACK_PERMISSION)
        _check_filter(status, STATUSES, "status")
        _check_filter(category, CATEGORIES, "category")
        _check_page(limit, offset)
        return await self._store.list_all_reports(
            reporter_subject=reporter,
            status=status,
            category=category,
            service=service,
            limit=limit,
            offset=offset,
        )

    async def triage_update(
        self, principal: Principal, report_id: str, update: TriageUpdate
    ) -> FeedbackReport:
        """Apply one triage change to any report and return the result."""
        self._require(principal, MANAGE_FEEDBACK_PERMISSION)
        update.validate()
        parsed = parse_report_id(report_id)
        if parsed is None or not await self._store.apply_triage(
            parsed,
            actor_subject=principal.subject,
            status=update.status,
            classification=update.classification,
            add_external_link=update.add_external_link,
            internal_note=update.internal_note,
            followup=update.followup,
        ):
            raise FeedbackNotFoundError
        return await self.triage_get(principal, report_id)
