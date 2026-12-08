"""The feedback inbox's one service layer (issue #587), shared by the MCP tools and the /v1 routes.

Every function takes the authenticated ``Principal`` and derives the scope
from it; no argument names the acting user. Every function that writes takes
``via``, the surface the request arrived on (``models.Via``), from its
adapter: the MCP tools pass ``agent``, the ``/v1`` routes ``human``. The user functions reach only
the store's ``*_own_*`` methods, keyed by ``principal.subject``. Every
function checks its permission itself (``report_feedback`` for the user
functions, ``manage_feedback`` for the triage ones), even though the gateway
already checks it on ``/mcp``, so a new caller of this layer cannot skip the
check by forgetting a dependency.

Every state change writes one audit record (``feedback.submitted``,
``feedback.followup_added``, ``feedback.triage_updated``) after the store
commits it, through ``_write_audit``. The record's ``args_summary`` holds the
report id, field names, enum values and ``via``, never text a reporter or
manager wrote. Reads write none.

A user may send one report per submission interval
(``FEEDBACK_SUBMIT_INTERVAL_SECONDS``), on ``/v1`` and ``/mcp`` together;
the window is in shared state, so it holds across replicas, and falls back
to a per-replica count while that store is unreachable. Follow-ups are
not limited, and a retry with an earlier report's idempotency key returns
that report rather than counting as a new one.

A client that cannot ask the user to confirm a report saves it as a draft
instead (``drafts.FeedbackDraftStore``, in the feedback database), and the
user reviews and sends or discards it in the portal.
"""

from __future__ import annotations

import math
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import structlog

from af_mcp_broker.audit import AuditRecord, write_audit
from af_mcp_broker.authorization import get_principal_permissions
from af_mcp_broker.errors import require
from af_mcp_broker.feedback.errors import (
    FeedbackDraftNotFoundError,
    FeedbackForbiddenError,
    FeedbackNotFoundError,
    FeedbackRateLimitedError,
    FeedbackValidationError,
)
from af_mcp_broker.feedback.models import (
    CATEGORIES,
    MAX_LIST_LIMIT,
    STATES,
    STATUSES,
    call_context,
    validate_followup_body,
)
from af_mcp_broker.feedback.store import parse_report_id
from af_mcp_broker.logging import current_request_id
from af_mcp_broker.shared_state import FallbackSharedState

if TYPE_CHECKING:
    from collections.abc import Callable

    from af_mcp_broker.authorization import EntitlementPolicy
    from af_mcp_broker.feedback.models import (
        FeedbackDraft,
        FeedbackPage,
        FeedbackReport,
        SavedDraft,
        TriageUpdate,
        Via,
    )
    from af_mcp_broker.feedback.notify import FeedbackNotify
    from af_mcp_broker.feedback.store import PostgresFeedbackStore
    from af_mcp_broker.notifications.outbox import OutboxMessage
    from af_mcp_broker.principal import Principal
    from af_mcp_broker.shared_state import SharedState
    from af_mcp_broker.usage import UsageStore

logger = structlog.get_logger(__name__)

REPORT_FEEDBACK_PERMISSION = "report_feedback"
MANAGE_FEEDBACK_PERMISSION = "manage_feedback"


def submit_window_key(subject: str) -> str:
    """Shared-state key of *subject*'s feedback submission window."""
    return f"feedback-submit:{subject}"


def _interval_text(seconds: int) -> str:
    if seconds % 60:
        return f"{seconds} seconds"
    minutes = seconds // 60
    return "minute" if minutes == 1 else f"{minutes} minutes"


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


def _triage_summary(update: TriageUpdate) -> str:
    """Name the fields *update* changes, with the new value of each enum or registry-name field; never the text of a link, note or reply."""
    changed = [
        name
        for name, value in (
            ("status", update.status),
            ("classification", update.classification),
            ("service", update.service),
            ("link", update.add_external_link),
            ("note", update.internal_note),
            ("reply", update.followup),
        )
        if value is not None
    ]
    summary = f"changed={','.join(changed)}"
    if update.status is not None:
        summary += f" status={update.status}"
    if update.service is not None:
        summary += f" service={update.service or 'none'}"
    return summary


class FeedbackService:
    """The feedback inbox's operations, scoped by the calling principal."""

    def __init__(
        self,
        store: PostgresFeedbackStore,
        policy: EntitlementPolicy,
        shared_state: SharedState,
        *,
        broker_version: str,
        service_names: frozenset[str],
        submit_interval_seconds: int,
        usage_store: UsageStore,
        notify: FeedbackNotify | None = None,
    ) -> None:
        self._store = store
        self._policy = policy
        # An outage of the shared store degrades the limit to a per-replica
        # count rather than refusing every submission.
        self._shared_state = FallbackSharedState(
            shared_state,
            component="feedback",
            effect="feedback submission limit is per-replica until the store recovers",
        )
        self._drafts = store.drafts()
        # 0 means no limit.
        self._submit_interval_seconds = submit_interval_seconds
        # None: the inbox announces nothing (no FEEDBACK_NOTIFY_CHANNELS).
        self._notify = notify
        # Resolves the audit_ids a report cites into the call's recorded fields.
        self._usage_store = usage_store
        self._broker_version = broker_version
        # The registry is fixed at boot, so the names a report may cite are too.
        self._service_names = service_names

    @property
    def broker_version(self) -> str:
        """The version every report records; the confirmation prompt shows it too."""
        return self._broker_version

    # -- the reporter's own reports ------------------------------------------

    async def submit(
        self, principal: Principal, draft: FeedbackDraft, *, via: Via
    ) -> FeedbackReport:
        """Store *draft* as a report owned by *principal*; a repeated idempotency key returns the first report."""
        self._check_draft(principal, draft)
        existing = await self._earlier_report_id(principal, draft)
        if existing is not None:
            return await self._own_report(principal, existing)
        await self._check_submit_window(principal)
        context: dict[str, Any] = {"broker_version": self._broker_version}
        if draft.client_name:
            context["client_name"] = draft.client_name
        if draft.audit_ids:
            context["calls"] = await self._calls(principal, draft.audit_ids)
        report_id = await self._store.insert_report(
            reporter_subject=principal.subject,
            category=draft.category,
            service=draft.service,
            summary=draft.summary,
            details=draft.details,
            audit_ids=draft.audit_ids,
            context=context,
            idempotency_key=draft.idempotency_key,
            via=via,
            notifications=self._announcement(principal, draft, via),
        )
        if self._submit_interval_seconds:
            await self._shared_state.incr_window(
                submit_window_key(principal.subject), self._submit_interval_seconds
            )
        await self._write_audit(
            principal,
            "feedback.submitted",
            REPORT_FEEDBACK_PERMISSION,
            f"report_id={report_id} category={draft.category}"
            + (f" service={draft.service}" if draft.service else "")
            + f" via={via}",
        )
        return await self._own_report(principal, report_id)

    async def _calls(
        self, principal: Principal, audit_ids: tuple[str, ...]
    ) -> list[dict[str, Any]]:
        """One ``call_context`` entry per cited id, copied now so it outlives the usage retention window.

        A usage store failure leaves the ids unresolved: a report is worth
        more than its context.
        """
        calls = []
        for audit_id in audit_ids:
            try:
                event = await self._usage_store.get_event(audit_id)
            except Exception as exc:  # noqa: BLE001 -- the report is submitted without the call's fields
                logger.warning(
                    "feedback.call_lookup_failed", audit_id=audit_id, error=str(exc)
                )
                event = None
            calls.append(call_context(audit_id, event, principal.subject))
        return calls

    def _announcement(
        self, principal: Principal, draft: FeedbackDraft, via: Via
    ) -> Callable[[str], list[OutboxMessage]] | None:
        notify = self._notify
        if notify is None:
            return None
        return lambda report_id: notify.submitted(report_id, draft, principal, via)

    async def check_can_submit(
        self, principal: Principal, draft: FeedbackDraft
    ) -> None:
        """Raise the error ``submit`` would raise for *draft* now, without storing anything.

        For a caller that asks the user to confirm first, so the user is
        never asked about a report that would then be refused.
        """
        self._check_draft(principal, draft)
        if await self._earlier_report_id(principal, draft) is None:
            await self._check_submit_window(principal)

    def _check_draft(self, principal: Principal, draft: FeedbackDraft) -> None:
        self._require(principal, REPORT_FEEDBACK_PERMISSION)
        draft.validate()
        if draft.service is not None and draft.service not in self._service_names:
            raise FeedbackValidationError(
                f"Unknown service '{draft.service}'; use a service name from "
                "af_list_mcp_servers, or leave it out."
            )

    async def _earlier_report_id(
        self, principal: Principal, draft: FeedbackDraft
    ) -> str | None:
        """Return the id of the report an earlier submission of *draft*'s idempotency key stored, if any."""
        if draft.idempotency_key is None:
            return None
        return await self._store.report_id_for_idempotency_key(
            principal.subject, draft.idempotency_key
        )

    async def _check_submit_window(self, principal: Principal) -> None:
        if not self._submit_interval_seconds:
            return
        window = await self._shared_state.get_window(
            submit_window_key(principal.subject)
        )
        if window is None:
            return
        raise FeedbackRateLimitedError(
            "Only one feedback report can be sent every "
            f"{_interval_text(self._submit_interval_seconds)}; add new findings "
            "to your last report as a follow-up instead.",
            retry_after_seconds=max(1, math.ceil(window.ttl_seconds)),
        )

    # -- drafts ---------------------------------------------------------------

    async def save_draft(self, principal: Principal, draft: FeedbackDraft) -> str:
        """Hold *draft* for *principal* to review and send in the portal; return its id."""
        self._check_draft(principal, draft)
        return await self._drafts.save(principal.subject, draft)

    async def get_draft(self, principal: Principal, draft_id: str) -> FeedbackDraft:
        """Return the draft *draft_id* as it was saved; another user's draft is not found."""
        self._require(principal, REPORT_FEEDBACK_PERMISSION)
        draft = await self._drafts.get(principal.subject, draft_id)
        if draft is None:
            raise FeedbackDraftNotFoundError
        return draft

    async def submit_draft(
        self, principal: Principal, draft_id: str, edited: FeedbackDraft, *, via: Via
    ) -> FeedbackReport:
        """Send the draft *draft_id* with the text the user *edited* in the portal.

        The client name and idempotency key come from the saved draft, not
        from the portal: the report records the agent that prepared it, and
        sending one draft twice (two portal tabs) stores one report.
        """
        saved = await self.get_draft(principal, draft_id)
        report = await self.submit(
            principal,
            replace(
                edited,
                client_name=saved.client_name,
                idempotency_key=saved.idempotency_key or f"draft:{draft_id}",
            ),
            via=via,
        )
        await self._drafts.delete_own(principal.subject, draft_id)
        return report

    async def list_drafts(self, principal: Principal) -> tuple[SavedDraft, ...]:
        """Return *principal*'s unexpired drafts, newest first."""
        self._require(principal, REPORT_FEEDBACK_PERMISSION)
        return await self._drafts.list_own(principal.subject)

    async def discard_draft(self, principal: Principal, draft_id: str) -> None:
        """Delete one of *principal*'s drafts unsent; another user's draft is not found."""
        self._require(principal, REPORT_FEEDBACK_PERMISSION)
        if not await self._drafts.delete_own(principal.subject, draft_id):
            raise FeedbackDraftNotFoundError
        logger.info(
            "feedback.draft_discarded", subject=principal.subject, draft_id=draft_id
        )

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
        state: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> FeedbackPage:
        """Return a page of *principal*'s reports, newest first; *state* is ``active`` or ``finished``."""
        self._require(principal, REPORT_FEEDBACK_PERMISSION)
        _check_filter(status, STATUSES, "status")
        _check_filter(state, STATES, "state")
        _check_page(limit, offset)
        page = await self._store.list_own_reports(
            principal.subject, status=status, state=state, limit=limit, offset=offset
        )
        return replace(
            page, reports=tuple(_reporter_view(report) for report in page.reports)
        )

    async def add_own_followup(
        self, principal: Principal, report_id: str, body: str, *, via: Via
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
            via=via,
        )
        await self._write_audit(
            principal,
            "feedback.followup_added",
            REPORT_FEEDBACK_PERMISSION,
            f"report_id={report_id} via={via}",
        )
        return await self._own_report(principal, report_id)

    async def _write_audit(
        self, principal: Principal, action: str, permission: str, args_summary: str
    ) -> None:
        """Write the audit record of a feedback state change by *principal*; *args_summary* must hold no reporter or manager text."""
        await write_audit(
            AuditRecord(
                subject=principal.subject,
                uid=principal.uid,
                permission=permission,
                target="mcp-gateway",
                action=action,
                action_type="state_change",
                args_summary=args_summary,
                timestamp=time.time(),
                request_id=current_request_id(),
            )
        )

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
        state: str | None = None,
        category: str | None = None,
        service: str | None = None,
        reporter: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> FeedbackPage:
        """Return a page of every user's reports, newest first; *reporter* only narrows the list."""
        self._require(principal, MANAGE_FEEDBACK_PERMISSION)
        _check_filter(status, STATUSES, "status")
        _check_filter(state, STATES, "state")
        _check_filter(category, CATEGORIES, "category")
        _check_page(limit, offset)
        return await self._store.list_all_reports(
            reporter_subject=reporter,
            status=status,
            state=state,
            category=category,
            service=service,
            limit=limit,
            offset=offset,
        )

    async def triage_update(
        self, principal: Principal, report_id: str, update: TriageUpdate, *, via: Via
    ) -> FeedbackReport:
        """Apply one triage change to any report and return the result."""
        self._require(principal, MANAGE_FEEDBACK_PERMISSION)
        update.validate()
        if update.service and update.service not in self._service_names:
            raise FeedbackValidationError(
                f"Unknown service '{update.service}'; use a service name from "
                "af_list_mcp_servers, or an empty string for no particular service."
            )
        parsed = parse_report_id(report_id)
        if parsed is None or not await self._store.apply_triage(
            parsed,
            actor_subject=principal.subject,
            status=update.status,
            classification=update.classification,
            add_external_link=update.add_external_link,
            internal_note=update.internal_note,
            followup=update.followup,
            via=via,
            service=update.service,
            expected_updated_at=update.expected_updated_at,
        ):
            raise FeedbackNotFoundError
        await self._write_audit(
            principal,
            "feedback.triage_updated",
            MANAGE_FEEDBACK_PERMISSION,
            f"report_id={report_id} {_triage_summary(update)} via={via}",
        )
        return await self.triage_get(principal, report_id)
