"""The feedback inbox's ``/v1`` routes (issue #587): ``/v1/feedback`` for a user's own reports, ``/v1/triage/feedback`` for feedback managers.

Thin adapters over ``FeedbackService``, which stays authoritative: it
applies the caller's scope in every query and checks ``report_feedback`` or
``manage_feedback`` itself. Each route also declares its permission with
``require_permission``, so a caller without it is refused before the body
is read, with the groups that grant it. No argument names the acting user;
``reporter`` on the triage list only narrows it.

There is no confirmation step: ``/v1`` accepts only a Keycloak JWT, so a
request here is the user's own action in the portal, never an agent's; every
route that writes records it as ``via="human"``. An
agent reports through the MCP tools, which ask the user first.

A draft is a report an agent prepared for a client that could not ask the
user to confirm it: ``GET /v1/feedback/drafts`` lists the caller's own
drafts, ``GET /v1/feedback/drafts/{draft_id}`` returns one to the user who
saved it, so the portal can show it for review, ``POST /v1/feedback`` with
its ``draft_id`` sends it, and ``DELETE /v1/feedback/drafts/{draft_id}``
discards it unsent.

The triage routes name each person beside their subject, from the admin user
search's profile cache (``BrokerState.user_search``); the reporter's routes
never do.

Every route answers 404 while the inbox is off (``FEEDBACK_ENABLED``).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from af_mcp_broker.api.auth import require_permission
from af_mcp_broker.broker_state import get_broker_state
from af_mcp_broker.feedback import (
    MAX_LIST_LIMIT,
    FeedbackDraft,
    FeedbackService,
    TriageUpdate,
)
from af_mcp_broker.feedback.views import (
    UNTRUSTED_NOTICE,
    FeedbackReportView,
    FeedbackSummaryView,
    SubjectNames,
    TriageReportView,
    TriageSummaryView,
    report_view,
    summary_view,
    triage_summary_views,
    triage_view,
)
from af_mcp_broker.principal import Principal

DISABLED_DETAIL = "The feedback inbox is not enabled on this deployment."

ReporterPrincipal = Annotated[Principal, Depends(require_permission("report_feedback"))]
ManagerPrincipal = Annotated[Principal, Depends(require_permission("manage_feedback"))]
Limit = Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)]
Offset = Annotated[int, Query(ge=0)]
StateFilter = Annotated[
    str | None,
    Query(
        description="active (not yet resolved or closed) or finished (resolved or closed); omit for both."
    ),
]


def _feedback_service(request: Request) -> FeedbackService:
    """Return the running inbox, or 404 while it is off."""
    feedback = get_broker_state(request).feedback
    if feedback is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=DISABLED_DETAIL
        )
    return feedback


Feedback = Annotated[FeedbackService, Depends(_feedback_service)]


def _names(request: Request) -> SubjectNames:
    """Return the display-name lookup the triage views use: the admin user search's profile cache."""
    return get_broker_state(request).user_search.display_names


# The inbox check is the routers' own dependency, so it runs before any
# route's permission check: a deployment without the inbox answers 404 to
# everyone alike.
router = APIRouter(
    prefix="/feedback", tags=["feedback"], dependencies=[Depends(_feedback_service)]
)
triage_router = APIRouter(
    prefix="/triage/feedback",
    tags=["feedback"],
    dependencies=[Depends(_feedback_service)],
)


class FeedbackSubmission(BaseModel):
    """A new report; the service validates the values."""

    model_config = ConfigDict(extra="forbid")

    category: str
    summary: str
    details: str
    service: str | None = None
    audit_ids: list[str] = Field(default_factory=list)
    idempotency_key: str | None = None
    # The draft this submission sends, when the user reviewed one an agent
    # saved; the report then records that agent's client name.
    draft_id: str | None = None


class FeedbackDraftView(BaseModel):
    """A saved draft, for the user who saved it to review."""

    draft_id: str
    category: str
    summary: str
    details: str
    service: str | None
    audit_ids: list[str]
    client_name: str | None


class FeedbackDraftSummary(BaseModel):
    """One of the caller's saved drafts, as the draft list shows it."""

    draft_id: str
    summary: str
    category: str
    service: str | None
    # Unix times, seconds.
    created_at: float
    expires_at: float


class FeedbackDraftList(BaseModel):
    """The caller's unexpired drafts, newest first."""

    drafts: list[FeedbackDraftSummary]


class FollowupSubmission(BaseModel):
    """A follow-up to one of the caller's reports."""

    model_config = ConfigDict(extra="forbid")

    body: str


class FeedbackList(BaseModel):
    """A page of the caller's reports, newest first, with the active and finished totals for the same filters."""

    reports: list[FeedbackSummaryView]
    has_more: bool
    active_count: int
    finished_count: int


class TriageList(BaseModel):
    """A page of every user's matching reports, newest first, with the active and finished totals for the same filters."""

    notice: str
    reports: list[TriageSummaryView]
    has_more: bool
    active_count: int
    finished_count: int


class TriageChange(BaseModel):
    """One triage change; at least one field is set."""

    model_config = ConfigDict(extra="forbid")

    status: str | None = None
    classification: str | None = None
    add_external_link: str | None = None
    internal_note: str | None = None
    followup: str | None = None
    # Corrects the service the report names: a registered service name, or
    # "" for no particular service.
    service: str | None = None
    # The report's updated_at as the manager read it; 409 if it changed since.
    expected_updated_at: float | None = None


# ---------------------------------------------------------------------------
# The reporter's routes
# ---------------------------------------------------------------------------


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=FeedbackReportView,
    summary="Report a problem with the platform",
)
async def submit_feedback(
    submission: FeedbackSubmission, principal: ReporterPrincipal, feedback: Feedback
) -> FeedbackReportView:
    """Store a report owned by the caller; a repeated ``idempotency_key`` returns the first report."""
    draft = FeedbackDraft(
        category=submission.category,
        summary=submission.summary,
        details=submission.details,
        service=submission.service,
        audit_ids=tuple(submission.audit_ids),
        client_name=None,
        idempotency_key=submission.idempotency_key,
    )
    if submission.draft_id is None:
        report = await feedback.submit(principal, draft, via="human")
    else:
        report = await feedback.submit_draft(
            principal, submission.draft_id, draft, via="human"
        )
    return report_view(report)


@router.get(
    "/drafts",
    response_model=FeedbackDraftList,
    summary="List the feedback drafts agents saved for me",
)
async def list_feedback_drafts(
    principal: ReporterPrincipal, feedback: Feedback
) -> FeedbackDraftList:
    """Return the caller's own unexpired drafts, newest first."""
    saved = await feedback.list_drafts(principal)
    return FeedbackDraftList(
        drafts=[
            FeedbackDraftSummary(
                draft_id=s.draft_id,
                summary=s.draft.summary,
                category=s.draft.category,
                service=s.draft.service,
                created_at=s.created_at,
                expires_at=s.expires_at,
            )
            for s in saved
        ]
    )


@router.get(
    "/drafts/{draft_id}",
    response_model=FeedbackDraftView,
    summary="Show a feedback draft an agent saved for me",
)
async def get_feedback_draft(
    draft_id: str, principal: ReporterPrincipal, feedback: Feedback
) -> FeedbackDraftView:
    """Return one of the caller's own saved drafts; another user's draft is not found."""
    draft = await feedback.get_draft(principal, draft_id)
    return FeedbackDraftView(
        draft_id=draft_id,
        category=draft.category,
        summary=draft.summary,
        details=draft.details,
        service=draft.service,
        audit_ids=list(draft.audit_ids),
        client_name=draft.client_name,
    )


@router.delete(
    "/drafts/{draft_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Discard a feedback draft an agent saved for me",
)
async def discard_feedback_draft(
    draft_id: str, principal: ReporterPrincipal, feedback: Feedback
) -> None:
    """Delete one of the caller's own drafts unsent; another user's draft is not found."""
    await feedback.discard_draft(principal, draft_id)


@router.get("", response_model=FeedbackList, summary="List my feedback reports")
async def list_feedback(
    principal: ReporterPrincipal,
    feedback: Feedback,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    state: StateFilter = None,
    limit: Limit = 20,
    offset: Offset = 0,
) -> FeedbackList:
    """Return a page of the caller's own reports, newest first."""
    page = await feedback.list_own(
        principal, status=status_filter, state=state, limit=limit, offset=offset
    )
    return FeedbackList(
        reports=[summary_view(r) for r in page.reports],
        has_more=page.has_more,
        active_count=page.active_count,
        finished_count=page.finished_count,
    )


@router.get(
    "/{report_id}",
    response_model=FeedbackReportView,
    summary="Show one of my feedback reports",
)
async def get_feedback(
    report_id: str, principal: ReporterPrincipal, feedback: Feedback
) -> FeedbackReportView:
    """Return one of the caller's reports; another user's answers 404."""
    return report_view(await feedback.get_own(principal, report_id))


@router.post(
    "/{report_id}/followups",
    status_code=status.HTTP_201_CREATED,
    response_model=FeedbackReportView,
    summary="Add to one of my feedback reports",
)
async def add_feedback_followup(
    report_id: str,
    submission: FollowupSubmission,
    principal: ReporterPrincipal,
    feedback: Feedback,
) -> FeedbackReportView:
    """Append a follow-up to one of the caller's reports and return the report."""
    return report_view(
        await feedback.add_own_followup(
            principal, report_id, submission.body, via="human"
        )
    )


# ---------------------------------------------------------------------------
# The triage routes
# ---------------------------------------------------------------------------


@triage_router.get("", response_model=TriageList, summary="List all feedback reports")
async def triage_list_feedback(
    request: Request,
    principal: ManagerPrincipal,
    feedback: Feedback,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    state: StateFilter = None,
    category: str | None = None,
    service: str | None = None,
    reporter: Annotated[
        str | None,
        Query(description="Only this reporter's subject; a filter, never an identity."),
    ] = None,
    limit: Limit = 20,
    offset: Offset = 0,
) -> TriageList:
    """Return a page of every user's reports, newest first, narrowed by any of the filters."""
    page = await feedback.triage_list(
        principal,
        status=status_filter,
        state=state,
        category=category,
        service=service,
        reporter=reporter,
        limit=limit,
        offset=offset,
    )
    return TriageList(
        notice=UNTRUSTED_NOTICE,
        reports=await triage_summary_views(page.reports, _names(request)),
        has_more=page.has_more,
        active_count=page.active_count,
        finished_count=page.finished_count,
    )


@triage_router.get(
    "/{report_id}", response_model=TriageReportView, summary="Show any feedback report"
)
async def triage_get_feedback(
    request: Request, report_id: str, principal: ManagerPrincipal, feedback: Feedback
) -> TriageReportView:
    """Return any user's report with its internal notes and history."""
    report = await feedback.triage_get(principal, report_id)
    return await triage_view(report, _names(request))


@triage_router.patch(
    "/{report_id}", response_model=TriageReportView, summary="Triage a feedback report"
)
async def triage_update_feedback(
    request: Request,
    report_id: str,
    change: TriageChange,
    principal: ManagerPrincipal,
    feedback: Feedback,
) -> TriageReportView:
    """Apply one triage change to any report and return the result."""
    report = await feedback.triage_update(
        principal,
        report_id,
        TriageUpdate(
            status=change.status,
            classification=change.classification,
            add_external_link=change.add_external_link,
            internal_note=change.internal_note,
            followup=change.followup,
            service=change.service,
            expected_updated_at=change.expected_updated_at,
        ),
        via="human",
    )
    return await triage_view(report, _names(request))
