"""Saved feedback drafts (issues #587, #661): reports an agent prepared for a user to review and send in the portal.

A draft is a row in the feedback database for ``DRAFT_TTL_SECONDS`` under an
unguessable id, recorded with the subject that saved it. Every query takes
that subject and filters on it in SQL, and on the expiry time, so another
user's draft, an expired one and an unknown id all read as missing. Saving
a draft purges every expired one, which keeps the table to the drafts saved
in the last ``DRAFT_TTL_SECONDS``. The rules (who may save, what a draft
must contain, how one is sent) are ``FeedbackService``'s; this module only
stores drafts.

The table is created with ``CREATE TABLE IF NOT EXISTS`` when the feedback
store starts (``PostgresFeedbackStore.start``), like the report tables.
"""

from __future__ import annotations

import secrets
import time
from typing import TYPE_CHECKING

from af_mcp_broker.feedback.models import FeedbackDraft, SavedDraft

if TYPE_CHECKING:
    import asyncpg

# How long a saved draft can be opened in the portal.
DRAFT_TTL_SECONDS = 7 * 24 * 3600

DRAFTS_DDL = """
CREATE TABLE IF NOT EXISTS af_mcp_feedback_drafts (
    draft_id text PRIMARY KEY,
    reporter_subject text NOT NULL,
    category text NOT NULL,
    service text,
    summary text NOT NULL,
    details text NOT NULL,
    audit_ids text[] NOT NULL,
    client_name text,
    idempotency_key text,
    created_at double precision NOT NULL,
    expires_at double precision NOT NULL
);
CREATE INDEX IF NOT EXISTS af_mcp_feedback_drafts_reporter
    ON af_mcp_feedback_drafts (reporter_subject, created_at DESC);
CREATE INDEX IF NOT EXISTS af_mcp_feedback_drafts_expires
    ON af_mcp_feedback_drafts (expires_at);
"""

_DRAFT_COLUMNS = """
    draft_id, category, service, summary, details, audit_ids, client_name,
    idempotency_key, created_at, expires_at
"""


def _saved_draft(row: asyncpg.Record) -> SavedDraft:
    return SavedDraft(
        draft_id=row["draft_id"],
        draft=FeedbackDraft(
            category=row["category"],
            summary=row["summary"],
            details=row["details"],
            service=row["service"],
            audit_ids=tuple(row["audit_ids"]),
            client_name=row["client_name"],
            idempotency_key=row["idempotency_key"],
        ),
        created_at=row["created_at"],
        expires_at=row["expires_at"],
    )


class FeedbackDraftStore:
    """Drafts in Postgres, each readable only by the subject that saved it and only until it expires."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def save(self, subject: str, draft: FeedbackDraft) -> str:
        """Store *draft* for *subject* and return its new id; expired drafts are purged in the same transaction."""
        draft_id = secrets.token_urlsafe(16)
        now = time.time()
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "DELETE FROM af_mcp_feedback_drafts WHERE expires_at <= $1", now
            )
            await conn.execute(
                """
                INSERT INTO af_mcp_feedback_drafts (
                    draft_id, reporter_subject, category, service, summary,
                    details, audit_ids, client_name, idempotency_key,
                    created_at, expires_at
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                """,
                draft_id,
                subject,
                draft.category,
                draft.service,
                draft.summary,
                draft.details,
                list(draft.audit_ids),
                draft.client_name,
                draft.idempotency_key,
                now,
                now + DRAFT_TTL_SECONDS,
            )
        return draft_id

    async def get(self, subject: str, draft_id: str) -> FeedbackDraft | None:
        """Return *subject*'s draft *draft_id*, or None when it is missing, expired or another subject's."""
        row = await self._pool.fetchrow(
            f"SELECT {_DRAFT_COLUMNS} FROM af_mcp_feedback_drafts "  # noqa: S608
            "WHERE draft_id = $1 AND reporter_subject = $2 AND expires_at > $3",
            draft_id,
            subject,
            time.time(),
        )
        return None if row is None else _saved_draft(row).draft

    async def list_own(self, subject: str) -> tuple[SavedDraft, ...]:
        """Return *subject*'s unexpired drafts, newest first."""
        rows = await self._pool.fetch(
            f"SELECT {_DRAFT_COLUMNS} FROM af_mcp_feedback_drafts "  # noqa: S608
            "WHERE reporter_subject = $1 AND expires_at > $2 "
            "ORDER BY created_at DESC, draft_id",
            subject,
            time.time(),
        )
        return tuple(_saved_draft(row) for row in rows)

    async def delete_own(self, subject: str, draft_id: str) -> bool:
        """Remove *subject*'s draft *draft_id*; False when it is missing, expired or another subject's."""
        deleted = await self._pool.fetchval(
            "DELETE FROM af_mcp_feedback_drafts "
            "WHERE draft_id = $1 AND reporter_subject = $2 AND expires_at > $3 "
            "RETURNING draft_id",
            draft_id,
            subject,
            time.time(),
        )
        return deleted is not None
