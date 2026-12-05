"""What the feedback inbox announces on its notification channels (issue #587).

Only enough for a feedback manager to decide to look: the category, the
service, the report id and status, the reporter's one-line summary and a
link to the report in the portal's Triage page.
Never the details, the reporter's identity or the attached context; the
portal shows those to someone allowed to see them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from af_mcp_broker.notifications import Notice

if TYPE_CHECKING:
    from af_mcp_broker.feedback.models import FeedbackDraft
    from af_mcp_broker.notifications.delivery import Notifier
    from af_mcp_broker.notifications.outbox import OutboxMessage

SUBMITTED_EVENT = "submitted"
# The portal's triage page for one report.
TRIAGE_PAGE = "/triage/?report={report_id}"


@dataclass(frozen=True)
class FeedbackNotify:
    """Where and when the inbox notifies: FEEDBACK_NOTIFY_CHANNELS and FEEDBACK_NOTIFY_EVENTS.

    *portal_url* is ``PORTAL_URL``; without it a notice carries the report id
    but no link, since a host-relative path is no use in a chat.
    """

    notifier: Notifier
    channels: tuple[str, ...]
    events: frozenset[str]
    portal_url: str

    def submitted(self, report_id: str, draft: FeedbackDraft) -> list[OutboxMessage]:
        """Return the messages announcing a new report, or none when that event is off."""
        if SUBMITTED_EVENT not in self.events:
            return []
        link = (
            self.portal_url.rstrip("/") + TRIAGE_PAGE.format(report_id=report_id)
            if self.portal_url
            else None
        )
        notice = Notice(
            title="New feedback report",
            fields=(
                ("Category", draft.category),
                ("Service", draft.service or "none"),
                ("Report", report_id),
                # Every new report starts in this status (FeedbackStore).
                ("Status", "submitted"),
            ),
            quote=draft.summary,
            link=link,
            link_text="Open in Triage",
        )
        return self.notifier.messages(
            self.channels, notice, source=f"feedback.{SUBMITTED_EVENT}"
        )
