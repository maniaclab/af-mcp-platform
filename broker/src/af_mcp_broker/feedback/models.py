"""The feedback inbox's records and input rules (issue #587).

A report has three parts: the submission (written once, never changed,
except that a feedback manager may correct the service it names), follow-ups
(append-only), and triage (status, classification, external links; written
only by feedback managers). Every triage change and every follow-up also
writes a history entry, so a corrected service keeps the reporter's original
as the first correction's old value.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, get_args
from urllib.parse import urlsplit

from af_mcp_broker.feedback.errors import FeedbackValidationError

if TYPE_CHECKING:
    from af_mcp_broker.usage import UsageEvent

# Problems with the platform or one of its integrations only. Access,
# resource and feature requests, account linking and general questions are
# out of scope by design.
Category = Literal[
    "broken_tool",
    "wrong_result",
    "schema_problem",
    "platform_problem",
    "documentation",
]
CATEGORIES: frozenset[str] = frozenset(get_args(Category))

Status = Literal[
    "submitted",
    "acknowledged",
    "in_progress",
    "forwarded",
    "resolved",
    "closed",
]
STATUSES: frozenset[str] = frozenset(get_args(Status))
# Setting one of these asks the manager to confirm first (the MCP tool's
# elicitation); the inbox treats the report as finished.
FINAL_STATUSES: frozenset[str] = frozenset({"resolved", "closed"})
# A list's state groups the statuses the way an issue tracker groups issues:
# a report is active until it reaches a final status, then finished. The
# names differ from every status, so a filter never means two things.
State = Literal["active", "finished"]
STATES: frozenset[str] = frozenset(get_args(State))

AuthorRole = Literal["reporter", "manager"]

# The surface an entry was written through, set by the broker from where the
# request arrived, never from client input: "agent" through /mcp (an AI agent
# drafted it), "human" through /v1 (a person typed it in the portal).
Via = Literal["agent", "human"]

MAX_SUMMARY_CHARS = 200
MAX_DETAILS_CHARS = 10_000
MAX_FOLLOWUP_CHARS = 5_000
MAX_AUDIT_IDS = 20
MAX_CLASSIFICATION_CHARS = 100
MAX_EXTERNAL_LINK_CHARS = 500
MAX_IDEMPOTENCY_KEY_CHARS = 200
MAX_LIST_LIMIT = 100


def _require_text(value: str, name: str, limit: int) -> None:
    if not value.strip():
        raise FeedbackValidationError(f"The {name} must not be empty.")
    if len(value) > limit:
        raise FeedbackValidationError(
            f"The {name} is {len(value)} characters; the limit is {limit}."
        )


def validate_followup_body(body: str) -> None:
    """Raise ``FeedbackValidationError`` unless *body* is a non-empty follow-up within the size limit."""
    _require_text(body, "follow-up", MAX_FOLLOWUP_CHARS)


def call_context(
    audit_id: str, event: UsageEvent | None, reporter_subject: str
) -> dict[str, Any]:
    """Return the context entry for one audit_id a report cites: what the broker recorded of that call, or the id alone when it has no record of it.

    Only the reporter's own calls resolve, so citing an id never reveals
    another user's call. No arguments and no result text are recorded.
    """
    if event is None or event.subject != reporter_subject:
        return {"audit_id": audit_id}
    entry: dict[str, Any] = {
        "audit_id": audit_id,
        "tool": event.method,
        "service": event.service,
        "outcome": event.outcome,
    }
    if event.duration_ms is not None:
        entry["duration_ms"] = event.duration_ms
    if event.status_code is not None:
        entry["status_code"] = event.status_code
    if event.upstream_status is not None:
        entry["upstream_status"] = event.upstream_status
    if event.backend_version is not None:
        entry["backend_version"] = event.backend_version
    entry["request_id"] = event.request_id
    return entry


@dataclass(frozen=True)
class FeedbackDraft:
    """A report as the caller submits it. The reporter is never part of it: the service takes that from the authenticated principal."""

    category: str
    summary: str
    details: str
    service: str | None
    audit_ids: tuple[str, ...]
    # The MCP client's self-reported name, when it sent one: context for
    # the manager, never an identity.
    client_name: str | None
    # Lets a client retry a submission without creating a second report;
    # unique per reporter.
    idempotency_key: str | None

    def validate(self) -> None:
        """Raise ``FeedbackValidationError`` for the first rule this draft breaks."""
        if self.category not in CATEGORIES:
            raise FeedbackValidationError(
                f"Unknown category '{self.category}'; use one of "
                f"{', '.join(sorted(CATEGORIES))}."
            )
        _require_text(self.summary, "summary", MAX_SUMMARY_CHARS)
        # A line break could forge an extra line ("Category: ...") in the
        # confirmation prompt the user reads; splitlines() knows every break
        # character, not only "\n".
        if self.summary.splitlines() != [self.summary]:
            raise FeedbackValidationError("The summary must be one line.")
        _require_text(self.details, "details", MAX_DETAILS_CHARS)
        if len(self.audit_ids) > MAX_AUDIT_IDS:
            raise FeedbackValidationError(
                f"A report may cite at most {MAX_AUDIT_IDS} audit_ids."
            )
        for audit_id in self.audit_ids:
            try:
                uuid.UUID(audit_id)
            except ValueError:
                raise FeedbackValidationError(
                    f"'{audit_id}' is not an audit_id: audit_ids are the UUIDs "
                    "tool errors end with."
                ) from None
        if (
            self.idempotency_key is not None
            and len(self.idempotency_key) > MAX_IDEMPOTENCY_KEY_CHARS
        ):
            raise FeedbackValidationError(
                f"The idempotency key is limited to {MAX_IDEMPOTENCY_KEY_CHARS} "
                "characters."
            )


@dataclass(frozen=True)
class SavedDraft:
    """A draft as stored for its owner: the report an agent prepared, with its id and lifetime."""

    draft_id: str
    draft: FeedbackDraft
    # Unix times, seconds; the draft is gone from expires_at on.
    created_at: float
    expires_at: float


@dataclass(frozen=True)
class TriageUpdate:
    """One feedback manager change: any combination of the fields below, at least one."""

    status: str | None = None
    classification: str | None = None
    add_external_link: str | None = None
    # Visible only to feedback managers.
    internal_note: str | None = None
    # Visible to the reporter too.
    followup: str | None = None
    # A correction of the service the report names: a registered service name,
    # or "" for no particular service (None already means "no change"). The
    # service layer checks the name against the registry.
    service: str | None = None
    # The report's updated_at when the manager read it; the change is refused
    # if the report changed since, so one manager never silently overwrites
    # another's. Not a change itself.
    expected_updated_at: float | None = None

    def validate(self) -> None:
        """Raise ``FeedbackValidationError`` for the first rule this update breaks."""
        if all(
            value is None
            for value in (
                self.status,
                self.classification,
                self.add_external_link,
                self.internal_note,
                self.followup,
                self.service,
            )
        ):
            raise FeedbackValidationError("There is nothing to update.")
        if self.status is not None and self.status not in STATUSES:
            raise FeedbackValidationError(
                f"Unknown status '{self.status}'; use one of "
                f"{', '.join(sorted(STATUSES))}."
            )
        if self.classification is not None:
            _require_text(
                self.classification, "classification", MAX_CLASSIFICATION_CHARS
            )
        if self.add_external_link is not None:
            link = self.add_external_link
            if len(link) > MAX_EXTERNAL_LINK_CHARS or urlsplit(link).scheme not in {
                "http",
                "https",
            }:
                raise FeedbackValidationError(
                    "An external link must be an http or https URL of at most "
                    f"{MAX_EXTERNAL_LINK_CHARS} characters."
                )
        if self.internal_note is not None:
            _require_text(self.internal_note, "internal note", MAX_FOLLOWUP_CHARS)
        if self.followup is not None:
            validate_followup_body(self.followup)


@dataclass(frozen=True)
class Followup:
    followup_id: str
    author_subject: str
    author_role: AuthorRole
    body: str
    # True for a manager's internal note, never shown to the reporter.
    internal: bool
    created_at: float
    via: Via


@dataclass(frozen=True)
class HistoryEntry:
    actor_subject: str
    # "status", "classification", "service", "external_link", "followup" or
    # "internal_note". A follow-up's or internal note's new_value is its
    # followup_id, never its text.
    field: str
    old_value: str | None
    new_value: str | None
    at: float
    via: Via


@dataclass(frozen=True)
class FeedbackReport:
    report_id: str
    reporter_subject: str
    category: str
    service: str | None
    summary: str
    details: str
    audit_ids: tuple[str, ...]
    # What the broker attached at submission: broker_version, client_name
    # when the client sent one, and calls (one ``call_context`` entry per
    # cited audit_id) when the report cites any.
    context: dict[str, Any]
    created_at: float
    status: str
    classification: str | None
    external_links: tuple[str, ...]
    updated_at: float
    # How the report itself was submitted.
    via: Via
    followups: tuple[Followup, ...] = field(default=())
    history: tuple[HistoryEntry, ...] = field(default=())


@dataclass(frozen=True)
class FeedbackSummary:
    """Counts over the whole inbox for the daily report: reports created since a moment (in all and per category), reports not in a final status, and when the oldest of those was created (None when there is none)."""

    new: int
    open: int
    oldest_open_at: float | None
    new_by_category: dict[str, int]


@dataclass(frozen=True)
class FeedbackPage:
    """One page of a report list, newest first.

    ``active_count`` and ``finished_count`` total every report matching the
    list's other filters, whatever its state, so a page can show both tabs.
    """

    reports: tuple[FeedbackReport, ...]
    has_more: bool
    active_count: int
    finished_count: int
