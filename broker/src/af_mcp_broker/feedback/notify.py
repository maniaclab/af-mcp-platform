"""What the feedback inbox announces on its notification channels (issue #587).

Only enough for a feedback manager to decide to look: the category, the
service, how the report was written (``agent`` through MCP, ``human`` in the
portal), the report id and status, the reporter's one-line summary and a
link to the report in the portal's Triage page, plus the reporter's display
name when the deployment allows it (FEEDBACK_NOTIFY_INCLUDE_REPORTER: a
name is personal data, and a chat is a third party).
Never the details or the attached context; the portal shows those to
someone allowed to see them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from af_mcp_broker.notifications import Notice

if TYPE_CHECKING:
    from af_mcp_broker.feedback.models import FeedbackDraft, Via
    from af_mcp_broker.notifications.delivery import Notifier
    from af_mcp_broker.notifications.outbox import OutboxMessage
    from af_mcp_broker.principal import Principal

SUBMITTED_EVENT = "submitted"
# The portal's triage page for one report.
TRIAGE_PAGE = "/triage/?report={report_id}"


@dataclass(frozen=True)
class FeedbackNotify:
    """Where and when the inbox notifies: FEEDBACK_NOTIFY_CHANNELS and FEEDBACK_NOTIFY_EVENTS.

    *portal_url* is ``PORTAL_URL``; without it a notice carries the report id
    but no link, since a host-relative path is no use in a chat.
    *include_reporter* is ``FEEDBACK_NOTIFY_INCLUDE_REPORTER``.
    """

    notifier: Notifier
    channels: tuple[str, ...]
    events: frozenset[str]
    portal_url: str
    include_reporter: bool = False

    def submitted(
        self, report_id: str, draft: FeedbackDraft, reporter: Principal, via: Via
    ) -> list[OutboxMessage]:
        """Return the messages announcing a new report, or none when that event is off."""
        if SUBMITTED_EVENT not in self.events:
            return []
        link = (
            self.portal_url.rstrip("/") + TRIAGE_PAGE.format(report_id=report_id)
            if self.portal_url
            else None
        )
        # The display name is user-editable text: it goes in as a field value,
        # which every renderer escapes. The subject stands in for a user with
        # no name.
        named = (
            (("Reporter", reporter.display_name or reporter.subject),)
            if self.include_reporter
            else ()
        )
        notice = Notice(
            title="New feedback report",
            fields=(
                *named,
                ("Category", draft.category),
                ("Service", draft.service or "none"),
                ("Via", via),
                ("Report", report_id),
                # Every new report starts in this status (FeedbackStore).
                ("Status", "submitted"),
            ),
            quote=draft.summary,
            link=link,
            link_text="Open in Triage",
            reference=report_id,
        )
        return self.notifier.messages(
            self.channels, notice, source=f"feedback.{SUBMITTED_EVENT}"
        )
