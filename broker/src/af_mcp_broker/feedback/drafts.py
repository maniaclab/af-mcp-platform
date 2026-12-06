"""Saved feedback drafts (issue #587): reports an agent prepared for a user whose client could not ask them to confirm.

A draft lives in shared state for ``DRAFT_TTL_SECONDS`` under an
unguessable id, recorded with the subject that saved it. Only that subject
reads it back; for anyone else it reads as missing, the same as an expired
or unknown id. The rules (who may save, what a draft must contain, how one
is sent) are ``FeedbackService``'s; this module only stores drafts.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import asdict
from typing import TYPE_CHECKING

from af_mcp_broker.feedback.models import FeedbackDraft

if TYPE_CHECKING:
    from af_mcp_broker.shared_state import SharedState

# How long a saved draft can be opened in the portal.
DRAFT_TTL_SECONDS = 7 * 24 * 3600


def draft_key(draft_id: str) -> str:
    """Shared-state key of the draft *draft_id*."""
    return f"feedback-draft:{draft_id}"


class FeedbackDraftStore:
    """Drafts in shared state, each readable only by the subject that saved it."""

    def __init__(self, shared_state: SharedState) -> None:
        self._shared_state = shared_state

    async def save(self, subject: str, draft: FeedbackDraft) -> str:
        """Store *draft* for *subject* and return its new id."""
        draft_id = secrets.token_urlsafe(16)
        record = {"subject": subject, **asdict(draft)}
        await self._shared_state.set(
            draft_key(draft_id), json.dumps(record), DRAFT_TTL_SECONDS
        )
        return draft_id

    async def get(self, subject: str, draft_id: str) -> FeedbackDraft | None:
        """Return *subject*'s draft *draft_id*, or None when it is missing, expired or another subject's."""
        raw = await self._shared_state.get(draft_key(draft_id))
        if raw is None:
            return None
        record = json.loads(raw)
        if record.pop("subject") != subject:
            return None
        record["audit_ids"] = tuple(record["audit_ids"])
        return FeedbackDraft(**record)

    async def delete(self, draft_id: str) -> None:
        """Remove the draft *draft_id*, if it still exists."""
        await self._shared_state.delete(draft_key(draft_id))
