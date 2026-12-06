"""Postgres storage for the feedback inbox (issue #587).

Scope is part of every query's signature: the ``*_own_*`` methods take the
reporter's subject and filter on it in SQL, and the ``*_any_*``/``*_all_*``
methods have no reporter scope at all. There is no method whose scope
depends on an argument being ``None``, so forgetting an argument cannot
widen a query. Deciding which one a caller may use is the service layer's
job (``FeedbackService``).

Submission columns appear in no ``UPDATE`` except ``service``, which a
feedback manager may correct (``apply_triage``, with a history entry); any
other correction is a follow-up.
Tables are created with ``CREATE TABLE IF NOT EXISTS``, like the usage and
maintenance stores.

Every report, follow-up and history entry records ``via``, the surface it was
written through (``models.Via``); the column is ``NOT NULL`` and holds only
``agent`` or ``human``, with no default, so every insert says how it was
written.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import TYPE_CHECKING, Any

import asyncpg

from af_mcp_broker.constants import POOL_MAX_SIZE, POOL_MIN_SIZE
from af_mcp_broker.errors import require
from af_mcp_broker.feedback.drafts import DRAFTS_DDL, FeedbackDraftStore
from af_mcp_broker.feedback.errors import FeedbackConflictError
from af_mcp_broker.feedback.models import (
    FINAL_STATUSES,
    FeedbackPage,
    FeedbackReport,
    FeedbackSummary,
    Followup,
    HistoryEntry,
)
from af_mcp_broker.notifications.outbox import OUTBOX_DDL, PostgresOutbox, enqueue

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from asyncpg.pool import PoolConnectionProxy

    from af_mcp_broker.feedback.models import AuthorRole, Via
    from af_mcp_broker.notifications.outbox import OutboxMessage

_DDL = """
CREATE TABLE IF NOT EXISTS af_mcp_feedback_reports (
    report_id uuid PRIMARY KEY,
    reporter_subject text NOT NULL,
    category text NOT NULL,
    service text,
    summary text NOT NULL,
    details text NOT NULL,
    audit_ids text[] NOT NULL,
    context jsonb NOT NULL,
    idempotency_key text,
    created_at double precision NOT NULL,
    status text NOT NULL,
    classification text,
    external_links text[] NOT NULL DEFAULT '{}',
    updated_at double precision NOT NULL,
    via text NOT NULL CHECK (via IN ('agent', 'human')),
    UNIQUE (reporter_subject, idempotency_key)
);
CREATE INDEX IF NOT EXISTS af_mcp_feedback_reports_reporter
    ON af_mcp_feedback_reports (reporter_subject, created_at DESC);
CREATE INDEX IF NOT EXISTS af_mcp_feedback_reports_status
    ON af_mcp_feedback_reports (status, created_at DESC);
CREATE TABLE IF NOT EXISTS af_mcp_feedback_followups (
    followup_id uuid PRIMARY KEY,
    -- Orders follow-ups written in one transaction, which share created_at.
    seq bigserial NOT NULL,
    report_id uuid NOT NULL
        REFERENCES af_mcp_feedback_reports (report_id) ON DELETE CASCADE,
    author_subject text NOT NULL,
    author_role text NOT NULL,
    body text NOT NULL,
    internal boolean NOT NULL,
    created_at double precision NOT NULL,
    via text NOT NULL CHECK (via IN ('agent', 'human'))
);
CREATE INDEX IF NOT EXISTS af_mcp_feedback_followups_report
    ON af_mcp_feedback_followups (report_id, seq);
CREATE TABLE IF NOT EXISTS af_mcp_feedback_history (
    history_id bigserial PRIMARY KEY,
    report_id uuid NOT NULL
        REFERENCES af_mcp_feedback_reports (report_id) ON DELETE CASCADE,
    actor_subject text NOT NULL,
    field text NOT NULL,
    old_value text,
    new_value text,
    at double precision NOT NULL,
    via text NOT NULL CHECK (via IN ('agent', 'human'))
);
CREATE INDEX IF NOT EXISTS af_mcp_feedback_history_report
    ON af_mcp_feedback_history (report_id, history_id);
"""

_REPORT_COLUMNS = """
    report_id, reporter_subject, category, service, summary, details,
    audit_ids, context::text AS context, created_at, status, classification,
    external_links, updated_at, via
"""

_FINAL_STATUSES = sorted(FINAL_STATUSES)


def parse_report_id(report_id: str) -> uuid.UUID | None:
    """Return *report_id* as a UUID, or None when it is not one (which callers treat as not found)."""
    try:
        return uuid.UUID(report_id)
    except ValueError:
        return None


def _report(
    row: asyncpg.Record,
    followups: tuple[Followup, ...] = (),
    history: tuple[HistoryEntry, ...] = (),
) -> FeedbackReport:
    return FeedbackReport(
        report_id=str(row["report_id"]),
        reporter_subject=row["reporter_subject"],
        category=row["category"],
        service=row["service"],
        summary=row["summary"],
        details=row["details"],
        audit_ids=tuple(row["audit_ids"]),
        context=json.loads(row["context"]),
        created_at=row["created_at"],
        status=row["status"],
        classification=row["classification"],
        external_links=tuple(row["external_links"]),
        updated_at=row["updated_at"],
        via=row["via"],
        followups=followups,
        history=history,
    )


class PostgresFeedbackStore:
    """Feedback reports, follow-ups and history in Postgres (asyncpg)."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None

    async def start(self) -> None:
        self._pool = await asyncpg.create_pool(
            self._dsn, min_size=POOL_MIN_SIZE, max_size=POOL_MAX_SIZE
        )
        async with self._pool.acquire() as conn:
            await conn.execute(_DDL)
            await conn.execute(DRAFTS_DDL)
            await conn.execute(OUTBOX_DDL)

    async def aclose(self) -> None:
        if self._pool is None:
            return
        await self._pool.close()
        self._pool = None

    def outbox(self) -> PostgresOutbox:
        """Return the notification outbox in this store's database, for the delivery worker."""
        return PostgresOutbox(self._require_pool())

    def drafts(self) -> FeedbackDraftStore:
        """Return the saved drafts in this store's database."""
        return FeedbackDraftStore(self._require_pool())

    def _require_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("PostgresFeedbackStore used before start()")
        return self._pool

    async def insert_report(
        self,
        *,
        reporter_subject: str,
        category: str,
        service: str | None,
        summary: str,
        details: str,
        audit_ids: tuple[str, ...],
        context: dict[str, Any],
        idempotency_key: str | None,
        via: Via,
        notifications: Callable[[str], Sequence[OutboxMessage]] | None = None,
    ) -> str:
        """Store a new report owned by *reporter_subject* and return its id; a repeated *idempotency_key* from the same reporter returns the first report's id instead.

        *notifications*, given the new report's id, returns the messages
        announcing it; they are enqueued in the same transaction, so they
        exist exactly when the report does. A repeated key stores nothing and
        enqueues nothing.
        """
        now = time.time()
        report_uuid = uuid.uuid4()
        async with self._require_pool().acquire() as conn, conn.transaction():
            report_id = await self._insert_report(
                conn,
                report_uuid,
                reporter_subject=reporter_subject,
                category=category,
                service=service,
                summary=summary,
                details=details,
                audit_ids=audit_ids,
                context=context,
                idempotency_key=idempotency_key,
                via=via,
                now=now,
            )
            if report_id is not None and notifications is not None:
                messages = notifications(str(report_id))
                if messages:
                    await enqueue(conn, messages)
        if report_id is None:
            # The conflict means the key is set and already used.
            existing = await self.report_id_for_idempotency_key(
                reporter_subject, require(idempotency_key, "a conflict needs a key")
            )
            return require(existing, "the conflicting report exists")
        return str(report_id)

    @staticmethod
    async def _insert_report(
        conn: PoolConnectionProxy[asyncpg.Record],
        report_uuid: uuid.UUID,
        *,
        reporter_subject: str,
        category: str,
        service: str | None,
        summary: str,
        details: str,
        audit_ids: tuple[str, ...],
        context: dict[str, Any],
        idempotency_key: str | None,
        via: Via,
        now: float,
    ) -> uuid.UUID | None:
        """Insert the report row; None when *idempotency_key* was already used."""
        return await conn.fetchval(
            """
            INSERT INTO af_mcp_feedback_reports (
                report_id, reporter_subject, category, service, summary,
                details, audit_ids, context, idempotency_key, created_at,
                status, updated_at, via
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10,
                    'submitted', $10, $11)
            ON CONFLICT (reporter_subject, idempotency_key) DO NOTHING
            RETURNING report_id
            """,
            report_uuid,
            reporter_subject,
            category,
            service,
            summary,
            details,
            list(audit_ids),
            json.dumps(context),
            idempotency_key,
            now,
            via,
        )

    async def report_id_for_idempotency_key(
        self, reporter_subject: str, idempotency_key: str
    ) -> str | None:
        """Return the id of *reporter_subject*'s report sent with *idempotency_key*, or None."""
        report_id = await self._require_pool().fetchval(
            "SELECT report_id FROM af_mcp_feedback_reports "
            "WHERE reporter_subject = $1 AND idempotency_key = $2",
            reporter_subject,
            idempotency_key,
        )
        return None if report_id is None else str(report_id)

    async def summary(self, *, since: float) -> FeedbackSummary:
        """Return the counts over every user's reports the daily report shows: reports created at or after *since*, in all and per category, and the reports not in a final status with the oldest one's creation time."""
        pool = self._require_pool()
        row = require(
            await pool.fetchrow(
                "SELECT count(*) FILTER (WHERE created_at >= $1) AS new, "
                "count(*) FILTER (WHERE NOT status = ANY($2::text[])) AS open, "
                "min(created_at) FILTER (WHERE NOT status = ANY($2::text[])) "
                "AS oldest_open_at FROM af_mcp_feedback_reports",
                since,
                _FINAL_STATUSES,
            ),
            "an aggregate query returns one row",
        )
        categories = await pool.fetch(
            "SELECT category, count(*) AS reports FROM af_mcp_feedback_reports "
            "WHERE created_at >= $1 GROUP BY category",
            since,
        )
        return FeedbackSummary(
            new=row["new"],
            open=row["open"],
            oldest_open_at=row["oldest_open_at"],
            new_by_category={r["category"]: r["reports"] for r in categories},
        )

    async def fetch_own_report(
        self, report_id: uuid.UUID, reporter_subject: str
    ) -> FeedbackReport | None:
        """Return the report if *reporter_subject* owns it, with its non-internal follow-ups and no history."""
        pool = self._require_pool()
        row = await pool.fetchrow(
            f"SELECT {_REPORT_COLUMNS} FROM af_mcp_feedback_reports "  # noqa: S608
            "WHERE report_id = $1 AND reporter_subject = $2",
            report_id,
            reporter_subject,
        )
        if row is None:
            return None
        return _report(row, await self._followups(pool, report_id, internal=False))

    async def fetch_any_report(self, report_id: uuid.UUID) -> FeedbackReport | None:
        """Return the report whoever owns it, with every follow-up and its history."""
        pool = self._require_pool()
        row = await pool.fetchrow(
            f"SELECT {_REPORT_COLUMNS} FROM af_mcp_feedback_reports "  # noqa: S608
            "WHERE report_id = $1",
            report_id,
        )
        if row is None:
            return None
        return _report(
            row,
            await self._followups(pool, report_id, internal=True),
            await self._history(pool, report_id),
        )

    async def list_own_reports(
        self,
        reporter_subject: str,
        *,
        status: str | None,
        state: str | None,
        limit: int,
        offset: int,
    ) -> FeedbackPage:
        """Return a page of *reporter_subject*'s reports, newest first, without follow-ups."""
        return await self._page(
            "reporter_subject = $1 AND ($2::text IS NULL OR status = $2)",
            [reporter_subject, status],
            state=state,
            limit=limit,
            offset=offset,
        )

    async def list_all_reports(
        self,
        *,
        reporter_subject: str | None,
        status: str | None,
        state: str | None,
        category: str | None,
        service: str | None,
        limit: int,
        offset: int,
    ) -> FeedbackPage:
        """Return a page of every user's reports matching the filters, newest first, without follow-ups. Each filter only narrows; ``None`` leaves it out."""
        return await self._page(
            "($1::text IS NULL OR reporter_subject = $1) "
            "AND ($2::text IS NULL OR status = $2) "
            "AND ($3::text IS NULL OR category = $3) "
            "AND ($4::text IS NULL OR service = $4)",
            [reporter_subject, status, category, service],
            state=state,
            limit=limit,
            offset=offset,
        )

    async def _page(
        self,
        where: str,
        args: list[Any],
        *,
        state: str | None,
        limit: int,
        offset: int,
    ) -> FeedbackPage:
        """Return one page of the reports matching *where* (a constant clause over ``$1..$len(args)``) and *state*, with the active and finished totals for *where*.

        Both reads run in one read-only ``REPEATABLE READ`` transaction, so
        they see one snapshot: the totals always agree with the page.
        """
        n = len(args)
        final, state_param = f"${n + 1}::text[]", f"${n + 2}::text"
        async with (
            self._require_pool().acquire() as conn,
            conn.transaction(isolation="repeatable_read", readonly=True),
        ):
            # One row past the page says whether another page follows.
            rows = await conn.fetch(
                f"SELECT {_REPORT_COLUMNS} FROM af_mcp_feedback_reports "  # noqa: S608
                f"WHERE {where} AND ({state_param} IS NULL "
                f"OR (status = ANY({final})) = ({state_param} = 'finished')) "
                f"ORDER BY created_at DESC, report_id LIMIT ${n + 3} OFFSET ${n + 4}",
                *args,
                _FINAL_STATUSES,
                state,
                limit + 1,
                offset,
            )
            counts = require(
                await conn.fetchrow(
                    "SELECT count(*) FILTER (WHERE NOT status = ANY("  # noqa: S608
                    f"{final})) AS active_count, "
                    f"count(*) FILTER (WHERE status = ANY({final})) AS finished_count "
                    f"FROM af_mcp_feedback_reports WHERE {where}",
                    *args,
                    _FINAL_STATUSES,
                ),
                "an aggregate query returns one row",
            )
        return FeedbackPage(
            reports=tuple(_report(row) for row in rows[:limit]),
            has_more=len(rows) > limit,
            active_count=counts["active_count"],
            finished_count=counts["finished_count"],
        )

    async def append_followup(
        self,
        report_id: uuid.UUID,
        *,
        author_subject: str,
        author_role: AuthorRole,
        body: str,
        internal: bool,
        via: Via,
    ) -> None:
        """Append a follow-up and its history entry in one transaction."""
        now = time.time()
        async with self._require_pool().acquire() as conn, conn.transaction():
            await self._insert_followup(
                conn,
                report_id,
                author_subject,
                author_role,
                body,
                internal=internal,
                via=via,
                now=now,
            )
            await conn.execute(
                "UPDATE af_mcp_feedback_reports SET updated_at = $2 "
                "WHERE report_id = $1",
                report_id,
                now,
            )

    async def apply_triage(
        self,
        report_id: uuid.UUID,
        *,
        actor_subject: str,
        status: str | None,
        classification: str | None,
        add_external_link: str | None,
        internal_note: str | None,
        followup: str | None,
        via: Via,
        service: str | None = None,
        expected_updated_at: float | None = None,
    ) -> bool:
        """Apply one manager change and its history entries in one transaction; False when the report does not exist.

        *service* corrects the service the report names; ``""`` clears it and
        None leaves it as it is.

        Raises ``FeedbackConflictError``, changing nothing, when
        *expected_updated_at* is given and the report's ``updated_at`` differs.
        """
        now = time.time()
        async with self._require_pool().acquire() as conn, conn.transaction():
            current = await conn.fetchrow(
                "SELECT status, classification, service, updated_at "
                "FROM af_mcp_feedback_reports WHERE report_id = $1 FOR UPDATE",
                report_id,
            )
            if current is None:
                return False
            # updated_at is a double precision value the caller read back
            # through JSON, which round-trips a float exactly, so equality
            # is the right test.
            if (
                expected_updated_at is not None
                and current["updated_at"] != expected_updated_at
            ):
                raise FeedbackConflictError
            changes: list[tuple[str, str | None, str | None]] = []
            if status is not None and status != current["status"]:
                changes.append(("status", current["status"], status))
            if (
                classification is not None
                and classification != current["classification"]
            ):
                changes.append(
                    ("classification", current["classification"], classification)
                )
            # None leaves the service alone; "" means no particular service.
            new_service = current["service"] if service is None else service or None
            if new_service != current["service"]:
                changes.append(("service", current["service"], new_service))
            if add_external_link is not None:
                changes.append(("external_link", None, add_external_link))
            await conn.execute(
                """
                UPDATE af_mcp_feedback_reports SET
                    status = COALESCE($2, status),
                    classification = COALESCE($3, classification),
                    external_links = CASE WHEN $4::text IS NULL
                        THEN external_links
                        ELSE array_append(external_links, $4::text) END,
                    updated_at = $5,
                    service = $6
                WHERE report_id = $1
                """,
                report_id,
                status,
                classification,
                add_external_link,
                now,
                new_service,
            )
            for field, old_value, new_value in changes:
                await self._insert_history(
                    conn,
                    report_id,
                    actor_subject,
                    field,
                    old_value,
                    new_value,
                    via=via,
                    now=now,
                )
            if internal_note is not None:
                await self._insert_followup(
                    conn,
                    report_id,
                    actor_subject,
                    "manager",
                    internal_note,
                    internal=True,
                    via=via,
                    now=now,
                )
            if followup is not None:
                await self._insert_followup(
                    conn,
                    report_id,
                    actor_subject,
                    "manager",
                    followup,
                    internal=False,
                    via=via,
                    now=now,
                )
        return True

    async def _insert_followup(
        self,
        conn: PoolConnectionProxy[asyncpg.Record],
        report_id: uuid.UUID,
        author_subject: str,
        author_role: AuthorRole,
        body: str,
        *,
        internal: bool,
        via: Via,
        now: float,
    ) -> None:
        followup_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO af_mcp_feedback_followups (followup_id, report_id, "
            "author_subject, author_role, body, internal, created_at, via) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
            followup_id,
            report_id,
            author_subject,
            author_role,
            body,
            internal,
            now,
            via,
        )
        await self._insert_history(
            conn,
            report_id,
            author_subject,
            "internal_note" if internal else "followup",
            None,
            str(followup_id),
            via=via,
            now=now,
        )

    @staticmethod
    async def _insert_history(
        conn: PoolConnectionProxy[asyncpg.Record],
        report_id: uuid.UUID,
        actor_subject: str,
        field: str,
        old_value: str | None,
        new_value: str | None,
        *,
        via: Via,
        now: float,
    ) -> None:
        await conn.execute(
            "INSERT INTO af_mcp_feedback_history (report_id, actor_subject, "
            "field, old_value, new_value, at, via) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7)",
            report_id,
            actor_subject,
            field,
            old_value,
            new_value,
            now,
            via,
        )

    @staticmethod
    async def _followups(
        pool: asyncpg.Pool, report_id: uuid.UUID, *, internal: bool
    ) -> tuple[Followup, ...]:
        """Return the report's follow-ups in order; internal notes only when *internal* is True."""
        rows = await pool.fetch(
            "SELECT followup_id, author_subject, author_role, body, internal, "
            "created_at, via FROM af_mcp_feedback_followups "
            "WHERE report_id = $1 AND ($2 OR NOT internal) "
            "ORDER BY seq",
            report_id,
            internal,
        )
        return tuple(
            Followup(
                followup_id=str(row["followup_id"]),
                author_subject=row["author_subject"],
                author_role=row["author_role"],
                body=row["body"],
                internal=row["internal"],
                created_at=row["created_at"],
                via=row["via"],
            )
            for row in rows
        )

    @staticmethod
    async def _history(
        pool: asyncpg.Pool, report_id: uuid.UUID
    ) -> tuple[HistoryEntry, ...]:
        rows = await pool.fetch(
            "SELECT actor_subject, field, old_value, new_value, at, via "
            "FROM af_mcp_feedback_history WHERE report_id = $1 "
            "ORDER BY history_id",
            report_id,
        )
        return tuple(
            HistoryEntry(
                actor_subject=row["actor_subject"],
                field=row["field"],
                old_value=row["old_value"],
                new_value=row["new_value"],
                at=row["at"],
                via=row["via"],
            )
            for row in rows
        )
