"""Postgres-backed ``UsageStore`` (asyncpg) -- the durable usage backend.

One raw event row per tool-call audit record, keyed by ``audit_id``:
inserting with ``ON CONFLICT (audit_id) DO NOTHING`` makes recording
idempotent, so redelivery of the same record (best-effort metering may hand
one over more than once) is safe by construction. Aggregation happens in
SQL at query time (``GROUP BY day, service, method, outcome``), keeping the
stored data raw enough to re-slice later without a schema change.

Each event row also has one child row per MCP content type in
``af_mcp_usage_event_content`` (``audit_id, content_type, blocks, bytes,
tokens_est``), written in the same transaction. ``content_type`` is an open
set (see ``audit/measure.py``), so a new content type is new rows, never a
schema change; the parent's ``result_bytes`` / ``result_tokens_est`` are the
totals over its children. A parent with no children (unmeasured, or written by
a replica that predates the breakdown) means "breakdown unknown", never an
error.

Raw rows are bounded by retention: ``rollup_and_prune`` folds rows older than
the window into the ``af_mcp_usage_daily`` rollup (keyed ``(day,
subject, service, method, outcome)``, the shape every read uses) and
deletes them in one statement; their child rows are folded into
``af_mcp_usage_daily_content`` (keyed like the daily rollup plus
``content_type``) in that same statement, before the delete cascades them away.
Reads sum raw rows and rollup rows, so a window answers identically before and
after a row moves. The usage-rollup CronJob runs the pass (usage/rollup.py);
the store itself never does.

The store runs over the process's one pool to the platform database
(``postgres.py``), whose DSN is ``settings.postgres_dsn`` -- with Crunchy
PGO, typically the ``uri`` key of the operator-generated
``<cluster>-pguser-<user>`` secret.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

import structlog

from af_mcp_broker.audit.measure import ContentMeasure
from af_mcp_broker.usage.store import (
    UNCLASSIFIED_ERROR_CLASS,
    SubjectActivity,
    UsageActivityCounts,
    UsageAggregate,
    UsageCallCount,
    UsageErrorText,
    UsageEvent,
    UsageOutcomeGroup,
    UsageOutcomeQuery,
    UsageOutcomes,
    UsageStore,
    order_outcome_groups,
    rank_error_groups,
    stored_error,
    window_start,
)

if TYPE_CHECKING:
    import asyncpg

    from af_mcp_broker.audit.logger import AuditRecord

logger = structlog.get_logger(__name__)

# Idempotent DDL run by start(). Deliberate: a handful of tables, indexes and
# ADD COLUMN IF NOT EXISTS statements do not justify a migration framework
# yet -- IF NOT EXISTS makes every broker start (and every replica racing
# another) safe against a schema that already exists. Revisit if a
# non-idempotent change ever shows up.
#
# The DO block is one migration (Elwood vocabulary: the public
# name for what a service exposes is a *method*): tables created before the
# rename carry a `tool` column, and renaming it here -- guarded, so it is
# idempotent and a no-op on fresh or already-migrated tables -- lets deploys
# self-migrate with no manual step. During a rolling deploy, not-yet-updated
# replicas briefly fail their inserts against the renamed column; usage is
# best-effort by contract (audit records are authoritative), so that window
# loses nothing that matters.
#
# The content tables are the second migration (the per-content-type
# breakdown): created IF NOT EXISTS, then backfilled. The backfill gives every
# measured event row (result_bytes > 0) that has no child rows one `text`
# child, and every daily row without content rows one `text` content row.
# Rows recorded without a breakdown measured only text, so `text` is what those
# totals were; `blocks` is NOT NULL and the backfill cannot know the real
# block count, so it is an approximation (1 per event row, `calls` per daily
# row). NOT EXISTS makes the backfill run exactly once per row however many
# times (or from however many replicas) the DDL runs, and ON CONFLICT DO
# NOTHING makes two replicas backfilling concurrently safe. It also adopts
# childless rows a not-yet-updated replica inserts during a rolling deploy --
# correctly, since that replica measures text only. Parents with
# result_bytes NULL or 0 are left childless: there is nothing to attribute.
#
# The user column is `subject` everywhere (logs, audit records, usage rows);
# tables created before that carry `principal_sub`, renamed here in every
# table that has one, guarded like the `tool` rename. A replica still running
# the previous release writes `principal_sub`, so its inserts fail (and are
# logged as usage.record_batch_failed with their audit ids) until it is
# replaced.
_DDL = """
DO $$
DECLARE
    usage_table TEXT;
BEGIN
    FOREACH usage_table IN ARRAY ARRAY[
        'af_mcp_usage_events', 'af_mcp_usage_daily', 'af_mcp_usage_daily_content'
    ] LOOP
        IF EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = usage_table
              AND column_name = 'principal_sub'
        ) THEN
            EXECUTE format(
                'ALTER TABLE %I RENAME COLUMN principal_sub TO subject', usage_table
            );
        END IF;
    END LOOP;
END $$;
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'af_mcp_usage_events'
          AND column_name = 'tool'
    ) THEN
        ALTER TABLE af_mcp_usage_events RENAME COLUMN tool TO method;
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS af_mcp_usage_events (
    audit_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    service TEXT NOT NULL,
    method TEXT NOT NULL,
    action_type TEXT NOT NULL,
    outcome TEXT NOT NULL,
    ts TIMESTAMPTZ NOT NULL,
    duration_ms DOUBLE PRECISION,
    result_bytes BIGINT,
    result_tokens_est BIGINT
);
-- token_id (the calling PAT's public lookup_id) and trace_id (OTel trace)
-- join a usage row to the token it was made with and to the trace; NULL for
-- a session JWT, for an untraced call, and on rows that predate the columns. Deliberately not
-- indexed: nothing reads by them yet, and an index would add write load.
ALTER TABLE af_mcp_usage_events ADD COLUMN IF NOT EXISTS token_id TEXT;
ALTER TABLE af_mcp_usage_events ADD COLUMN IF NOT EXISTS trace_id TEXT;
-- status_code (the status the broker refused the call with), upstream_status
-- (the backend's failure status) and backend_version (its reported
-- serverInfo.version) are NULL where the call has none, and on rows that
-- predate the columns. Not indexed, for the same reason as the two above.
ALTER TABLE af_mcp_usage_events ADD COLUMN IF NOT EXISTS status_code INTEGER;
ALTER TABLE af_mcp_usage_events ADD COLUMN IF NOT EXISTS upstream_status INTEGER;
ALTER TABLE af_mcp_usage_events ADD COLUMN IF NOT EXISTS backend_version TEXT;
-- error_class and error (truncated to USAGE_ERROR_MAX_CHARS) say why an error
-- call failed once its audit line is gone; NULL on a success and on rows
-- that predate the columns. Read only by the admin outcome breakdown, over a
-- ts range, so not indexed either.
ALTER TABLE af_mcp_usage_events ADD COLUMN IF NOT EXISTS error_class TEXT;
ALTER TABLE af_mcp_usage_events ADD COLUMN IF NOT EXISTS error TEXT;
CREATE INDEX IF NOT EXISTS af_mcp_usage_events_principal_ts
    ON af_mcp_usage_events (subject, ts);
CREATE INDEX IF NOT EXISTS af_mcp_usage_events_ts
    ON af_mcp_usage_events (ts);
CREATE TABLE IF NOT EXISTS af_mcp_usage_daily (
    day DATE NOT NULL,
    subject TEXT NOT NULL,
    service TEXT NOT NULL,
    method TEXT NOT NULL,
    outcome TEXT NOT NULL,
    calls BIGINT NOT NULL,
    duration_ms DOUBLE PRECISION NOT NULL,
    result_bytes BIGINT NOT NULL,
    result_tokens_est BIGINT NOT NULL,
    PRIMARY KEY (day, subject, service, method, outcome)
);
CREATE INDEX IF NOT EXISTS af_mcp_usage_daily_principal_day
    ON af_mcp_usage_daily (subject, day);
CREATE TABLE IF NOT EXISTS af_mcp_usage_event_content (
    audit_id TEXT NOT NULL REFERENCES af_mcp_usage_events (audit_id) ON DELETE CASCADE,
    content_type TEXT NOT NULL,
    blocks BIGINT NOT NULL,
    bytes BIGINT NOT NULL,
    tokens_est BIGINT NOT NULL,
    PRIMARY KEY (audit_id, content_type)
);
CREATE TABLE IF NOT EXISTS af_mcp_usage_daily_content (
    day DATE NOT NULL,
    subject TEXT NOT NULL,
    service TEXT NOT NULL,
    method TEXT NOT NULL,
    outcome TEXT NOT NULL,
    content_type TEXT NOT NULL,
    blocks BIGINT NOT NULL,
    bytes BIGINT NOT NULL,
    tokens_est BIGINT NOT NULL,
    PRIMARY KEY (day, subject, service, method, outcome, content_type)
);
CREATE INDEX IF NOT EXISTS af_mcp_usage_daily_content_principal_day
    ON af_mcp_usage_daily_content (subject, day);
INSERT INTO af_mcp_usage_event_content (
    audit_id, content_type, blocks, bytes, tokens_est
)
SELECT e.audit_id, 'text', 1, e.result_bytes, coalesce(e.result_tokens_est, 0)
FROM af_mcp_usage_events e
WHERE e.result_bytes > 0
  AND NOT EXISTS (
      SELECT 1 FROM af_mcp_usage_event_content c WHERE c.audit_id = e.audit_id
  )
ON CONFLICT DO NOTHING;
INSERT INTO af_mcp_usage_daily_content (
    day, subject, service, method, outcome,
    content_type, blocks, bytes, tokens_est
)
SELECT d.day, d.subject, d.service, d.method, d.outcome,
       'text', d.calls, d.result_bytes, d.result_tokens_est
FROM af_mcp_usage_daily d
WHERE d.result_bytes > 0
  AND NOT EXISTS (
      SELECT 1 FROM af_mcp_usage_daily_content c
      WHERE c.day = d.day AND c.subject = d.subject
        AND c.service = d.service AND c.method = d.method
        AND c.outcome = d.outcome
  )
ON CONFLICT DO NOTHING;
"""

_INSERT = """
INSERT INTO af_mcp_usage_events (
    audit_id, request_id, subject, service, method, action_type,
    outcome, ts, duration_ms, result_bytes, result_tokens_est,
    token_id, trace_id, status_code, upstream_status, backend_version,
    error_class, error
) VALUES (
    $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16,
    $17, $18
)
ON CONFLICT (audit_id) DO NOTHING
"""

_INSERT_CONTENT = """
INSERT INTO af_mcp_usage_event_content (
    audit_id, content_type, blocks, bytes, tokens_est
) VALUES ($1, $2, $3, $4, $5)
ON CONFLICT (audit_id, content_type) DO NOTHING
"""

# One call by audit_id, over the table's primary key.
_EVENT_QUERY = """
SELECT audit_id, subject, service, method, outcome, request_id, duration_ms,
       status_code, upstream_status, backend_version, ts, error_class, error
FROM af_mcp_usage_events WHERE audit_id = $1
"""

# The admin outcome breakdown (PostgresUsageStore.outcomes) reads raw rows
# over a half-open ts range ($1, $2), optionally narrowed to one service ($3),
# method ($4) and subject ($5); a NULL filter matches every row. The plain
# range on ``ts`` keeps the ts index usable.
_OUTCOME_FILTER = """
WHERE ts >= $1 AND ts < $2
  AND ($3::text IS NULL OR service = $3)
  AND ($4::text IS NULL OR method = $4)
  AND ($5::text IS NULL OR subject = $5)
"""

# The SQL key of each UsageOutcomeQuery.group_by, matching store.py's
# _outcome_key. Only these fixed strings (and the module constant
# UNCLASSIFIED_ERROR_CLASS) are ever interpolated into _OUTCOME_GROUPS_QUERY;
# UsageOutcomeQuery refuses any other group_by.
_OUTCOME_KEYS: dict[str, str] = {
    "service": "service",
    "method": "method",
    "subject": "subject",
    # store.py's HOUR_KEY_FORMAT, in to_char's syntax.
    "hour": """to_char(date_trunc('hour', ts AT TIME ZONE 'UTC'), 'YYYY-MM-DD"T"HH24:00:00"Z"')""",
    "error_class": (
        "coalesce(error_class, CASE WHEN outcome = 'error' "
        f"THEN '{UNCLASSIFIED_ERROR_CLASS}' ELSE outcome END)"
    ),
}

# percentile_cont ignores NULL durations, as store.py's percentile_cont is
# only handed the measured ones.
_OUTCOME_GROUPS_QUERY = f"""
SELECT {{key}} AS key,
       count(*)::bigint AS calls,
       count(*) FILTER (WHERE outcome = 'error')::bigint AS errors,
       count(DISTINCT subject)::bigint AS subjects,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms) AS p50_duration_ms,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms) AS p95_duration_ms,
       max(duration_ms) AS max_duration_ms
FROM af_mcp_usage_events
{_OUTCOME_FILTER}
GROUP BY 1
"""  # noqa: S608 -- interpolates only the module-level constant _OUTCOME_FILTER (and later an _OUTCOME_KEYS value); request values are bound parameters ($1..$5)

# The window's error calls per identical text, for store.py's
# rank_error_groups to merge by fingerprint. The fingerprint is computed in
# Python, not here, so both backends share one implementation of it; grouping
# by identical text first keeps the rows returned to the distinct texts, not
# the calls. audit_id is the most recent call's, ties by the larger id, as
# the in-memory store picks it.
_ERROR_TEXTS_QUERY = f"""
SELECT service, method, error_class, error,
       count(*)::bigint AS calls,
       array_agg(DISTINCT subject) AS subjects,
       min(ts) AS first_seen,
       max(ts) AS last_seen,
       (array_agg(audit_id ORDER BY ts DESC, audit_id DESC))[1] AS audit_id
FROM af_mcp_usage_events
{_OUTCOME_FILTER}
  AND outcome = 'error'
GROUP BY service, method, error_class, error
"""  # noqa: S608 -- interpolates only the module-level constant _OUTCOME_FILTER; request values are bound parameters ($1..$5)

# The distinct failures of the window before the query's (same filters), for
# rank_error_groups's recurring flag.
_EARLIER_ERROR_TEXTS_QUERY = f"""
SELECT DISTINCT service, method, error_class, error
FROM af_mcp_usage_events
{_OUTCOME_FILTER}
  AND outcome = 'error'
"""  # noqa: S608 -- interpolates only the module-level constant _OUTCOME_FILTER; request values are bound parameters ($1..$5)

# Advisory lock key serializing runs of the rollup job (see
# rollup_and_prune). Arbitrary but fixed: ASCII "afmcusg" + 1.
_ROLLUP_LOCK_KEY = 0x61666D6375736701

# The window bound is computed in Python (usage/store.py's window_start) and
# passed in, so both backends share one definition of "trailing N days". The
# raw-row predicate is a plain range on ``ts`` (bound = UTC midnight of the
# window's first day) so the ts / (subject, ts) indexes stay usable;
# wrapping ``ts`` in ``(ts AT TIME ZONE 'UTC')::date`` there defeats them.
# The cast stays in the SELECT list, where it costs nothing.
_RAW_QUERY = """
SELECT (ts AT TIME ZONE 'UTC')::date AS day,
       service, method, outcome,
       count(*)::bigint AS calls,
       coalesce(sum(duration_ms), 0)::double precision AS duration_ms,
       coalesce(sum(result_bytes), 0)::bigint AS result_bytes,
       coalesce(sum(result_tokens_est), 0)::bigint AS result_tokens_est
FROM af_mcp_usage_events
WHERE subject = $1 AND ts >= $2
GROUP BY day, service, method, outcome
"""

# Raw rows plus rolled-up days, summed per key: a key can appear in both when
# a late-arriving old row is still waiting for the next rollup pass.
_QUERY = f"""
SELECT day, service, method, outcome,
       sum(calls)::bigint AS calls,
       sum(duration_ms)::double precision AS duration_ms,
       sum(result_bytes)::bigint AS result_bytes,
       sum(result_tokens_est)::bigint AS result_tokens_est
FROM (
    {_RAW_QUERY}
    UNION ALL
    SELECT day, service, method, outcome,
           calls, duration_ms, result_bytes, result_tokens_est
    FROM af_mcp_usage_daily
    WHERE subject = $1 AND day >= $3
) AS merged
GROUP BY day, service, method, outcome
ORDER BY day, service, method, outcome
"""  # noqa: S608 -- interpolates only the module-level constant _RAW_QUERY; request values are bound parameters ($1..$3)

# The per-content-type counterpart of _QUERY. Only rows that have children
# appear; parents without children are "breakdown unknown" and contribute
# nothing here (their totals are in _QUERY).
_CONTENT_RAW_QUERY = """
SELECT (e.ts AT TIME ZONE 'UTC')::date AS day,
       e.service, e.method, e.outcome, c.content_type,
       sum(c.blocks)::bigint AS blocks,
       sum(c.bytes)::bigint AS bytes,
       sum(c.tokens_est)::bigint AS tokens_est
FROM af_mcp_usage_events e
JOIN af_mcp_usage_event_content c ON c.audit_id = e.audit_id
WHERE e.subject = $1 AND e.ts >= $2
GROUP BY day, e.service, e.method, e.outcome, c.content_type
"""

_CONTENT_QUERY = f"""
SELECT day, service, method, outcome, content_type,
       sum(blocks)::bigint AS blocks,
       sum(bytes)::bigint AS bytes,
       sum(tokens_est)::bigint AS tokens_est
FROM (
    {_CONTENT_RAW_QUERY}
    UNION ALL
    SELECT day, service, method, outcome, content_type, blocks, bytes, tokens_est
    FROM af_mcp_usage_daily_content
    WHERE subject = $1 AND day >= $3
) AS merged
GROUP BY day, service, method, outcome, content_type
"""  # noqa: S608 -- interpolates only the module-level constant _CONTENT_RAW_QUERY; request values are bound parameters ($1..$3)

# Latest call per subject: the raw rows' own timestamps plus each rolled-up
# day's midnight (a rolled-up row has no finer time than its day).
_RAW_SUBJECT_ACTIVITY_QUERY = """
SELECT subject, ts AS seen FROM af_mcp_usage_events WHERE ts >= $1
"""

_SUBJECTS_SEEN = f"""
    {_RAW_SUBJECT_ACTIVITY_QUERY}
    UNION ALL
    SELECT subject, day::timestamp AT TIME ZONE 'UTC' AS seen
    FROM af_mcp_usage_daily WHERE day >= $2
"""  # noqa: S608 -- interpolates only the module-level constant _RAW_SUBJECT_ACTIVITY_QUERY; request values are bound parameters ($1, $2)

_SUBJECT_ACTIVITY_QUERY = f"""
SELECT subject, max(seen) AS last_seen
FROM ({_SUBJECTS_SEEN}) AS merged
GROUP BY subject
ORDER BY last_seen DESC
"""  # noqa: S608 -- interpolates only the module-level constant _SUBJECTS_SEEN; request values are bound parameters ($1, $2)

# Aggregate activity for the admin usage summary. Old days live only in the
# rollup once pruned, so both counts read raw rows and rollup rows; COUNT
# (DISTINCT) over the union counts a subject present in both tables once.
_ACTIVE_SUBJECTS_QUERY = f"""
SELECT count(DISTINCT subject)::bigint FROM ({_SUBJECTS_SEEN}) AS merged
"""  # noqa: S608 -- interpolates only the module-level constant _SUBJECTS_SEEN; request values are bound parameters ($1, $2)

_RAW_SERVICE_CALLS_QUERY = """
SELECT subject, service, count(*)::bigint AS calls
FROM af_mcp_usage_events WHERE ts >= $1
GROUP BY subject, service
"""

_SERVICE_CALLS_QUERY = f"""
SELECT service, count(DISTINCT subject)::bigint AS users, sum(calls)::bigint AS calls
FROM (
    {_RAW_SERVICE_CALLS_QUERY}
    UNION ALL
    SELECT subject, service, sum(calls)::bigint AS calls
    FROM af_mcp_usage_daily WHERE day >= $2
    GROUP BY subject, service
) AS merged
GROUP BY service
ORDER BY service
"""  # noqa: S608 -- interpolates only the module-level constant _RAW_SERVICE_CALLS_QUERY; request values are bound parameters ($1, $2)

# The earliest day with any record, over raw rows and rollup rows alike.
_FIRST_ACTIVITY_DAY_QUERY = """
SELECT least(
    (SELECT (min(ts) AT TIME ZONE 'UTC')::date FROM af_mcp_usage_events),
    (SELECT min(day) FROM af_mcp_usage_daily)
)
"""

# The daily report's usage section (PostgresUsageStore.calls_since): every
# call since a moment, per subject, service, method and outcome. A plain range
# on ``ts`` keeps the ts index usable.
_CALLS_SINCE_QUERY = """
SELECT subject, service, method, outcome, count(*)::bigint AS calls
FROM af_mcp_usage_events WHERE ts >= $1
GROUP BY subject, service, method, outcome
"""

# Folds every raw row older than $1 into the daily rollup and deletes it in
# ONE statement: the rows the DELETE returns are exactly the rows summed, so
# nothing is counted twice or lost even if a row is inserted concurrently.
# The CTE chain does the same for the child rows: they are summed into the
# daily content rollup in the very statement that deletes their parents.
# ON CONFLICT adds to an existing daily row (a late-arriving old row lands in
# a day that was already rolled up), which is correct because each raw row
# is summed exactly once, in the statement that deletes it.
_ROLLUP = """
WITH moved AS (
    DELETE FROM af_mcp_usage_events
    WHERE ts < $1
    RETURNING audit_id, subject, service, method, outcome, ts,
              duration_ms, result_bytes, result_tokens_est
),
folded_content AS (
    -- Reads the children from the statement's own snapshot, so they are
    -- still visible although the DELETE above cascades them away.
    INSERT INTO af_mcp_usage_daily_content AS dc (
        day, subject, service, method, outcome,
        content_type, blocks, bytes, tokens_est
    )
    SELECT (m.ts AT TIME ZONE 'UTC')::date, m.subject, m.service,
           m.method, m.outcome, c.content_type,
           sum(c.blocks)::bigint, sum(c.bytes)::bigint, sum(c.tokens_est)::bigint
    FROM moved m
    JOIN af_mcp_usage_event_content c ON c.audit_id = m.audit_id
    GROUP BY 1, 2, 3, 4, 5, 6
    ON CONFLICT (day, subject, service, method, outcome, content_type)
    DO UPDATE SET
        blocks = dc.blocks + EXCLUDED.blocks,
        bytes = dc.bytes + EXCLUDED.bytes,
        tokens_est = dc.tokens_est + EXCLUDED.tokens_est
)
INSERT INTO af_mcp_usage_daily AS d (
    day, subject, service, method, outcome,
    calls, duration_ms, result_bytes, result_tokens_est
)
SELECT (ts AT TIME ZONE 'UTC')::date, subject, service, method, outcome,
       count(*),
       coalesce(sum(duration_ms), 0),
       coalesce(sum(result_bytes), 0),
       coalesce(sum(result_tokens_est), 0)
FROM moved
GROUP BY 1, 2, 3, 4, 5
ON CONFLICT (day, subject, service, method, outcome) DO UPDATE SET
    calls = d.calls + EXCLUDED.calls,
    duration_ms = d.duration_ms + EXCLUDED.duration_ms,
    result_bytes = d.result_bytes + EXCLUDED.result_bytes,
    result_tokens_est = d.result_tokens_est + EXCLUDED.result_tokens_est
"""


def _utc_midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


class PostgresUsageStore(UsageStore):
    """Usage store over the ``af_mcp_usage_events`` table, on the process's shared asyncpg *pool* (postgres.py)."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def start(self) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(_DDL)

    async def aclose(self) -> None:
        """Nothing to release: the pool is its opener's to close (postgres.py)."""

    @staticmethod
    def _insert_args(record: AuditRecord) -> tuple[Any, ...]:
        return (
            record.audit_id,
            record.request_id,
            record.subject,
            record.mcp_service,
            record.action,
            record.action_type,
            record.outcome,
            datetime.fromtimestamp(record.timestamp, tz=UTC),
            record.duration_ms,
            record.result_bytes,
            record.result_tokens_est,
            record.token_id,
            record.trace_id,
            record.status_code,
            record.upstream_status,
            record.backend_version,
            record.error_class,
            stored_error(record),
        )

    @staticmethod
    def _content_args(record: AuditRecord) -> list[tuple[Any, ...]]:
        return [
            (record.audit_id, content_type, m.blocks, m.bytes, m.tokens_est)
            for content_type, m in (record.result_content or {}).items()
        ]

    async def record(self, record: AuditRecord) -> None:
        if record.mcp_service is None:
            # Defensive: only tool-call records are usage (the pipeline-side
            # helper already filters these out before they get here).
            return
        # Parent and children in one transaction: a reader never sees a
        # measured parent without its breakdown.
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(_INSERT, *self._insert_args(record))
            content_args = self._content_args(record)
            if content_args:
                await conn.executemany(_INSERT_CONTENT, content_args)

    async def record_many(self, records: list[AuditRecord]) -> None:
        # executemany over one multi-row INSERT (per table): asyncpg prepares the
        # statement once and pipelines every argument tuple in a single
        # round trip, with no SQL to build and no 32767-bind-parameter
        # ceiling to size USAGE_BATCH_MAX against. ON CONFLICT DO NOTHING
        # also dedups a repeated audit_id inside the batch. The batch runs in
        # one explicit transaction, so it is all-or-nothing: one rejected row
        # rolls back its siblings, and the caller (usage.record_usage_batch)
        # counts every row of a failed batch as failed.
        usage = [record for record in records if record.mcp_service is not None]
        if not usage:
            return
        content_args = [args for record in usage for args in self._content_args(record)]
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.executemany(_INSERT, [self._insert_args(r) for r in usage])
            if content_args:
                await conn.executemany(_INSERT_CONTENT, content_args)

    async def get_event(self, audit_id: str) -> UsageEvent | None:
        row = await self._pool.fetchrow(_EVENT_QUERY, audit_id)
        return None if row is None else UsageEvent(**row)

    async def outcomes(self, query: UsageOutcomeQuery) -> UsageOutcomes:
        narrow = (query.service, query.method, query.subject)
        filters = (query.since, query.until, *narrow)
        group_rows = await self._pool.fetch(
            _OUTCOME_GROUPS_QUERY.format(key=_OUTCOME_KEYS[query.group_by]), *filters
        )
        text_rows = await self._pool.fetch(_ERROR_TEXTS_QUERY, *filters)
        earlier_rows = await self._pool.fetch(
            _EARLIER_ERROR_TEXTS_QUERY, query.earlier_since, query.since, *narrow
        )
        groups = [UsageOutcomeGroup(**row) for row in group_rows]
        texts = [
            UsageErrorText(**{**row, "subjects": frozenset(row["subjects"])})
            for row in text_rows
        ]
        earlier = [
            (row["service"], row["method"], row["error_class"], row["error"])
            for row in earlier_rows
        ]
        return UsageOutcomes(
            groups=order_outcome_groups(groups, query.group_by),
            top_errors=rank_error_groups(texts, earlier, query.error_limit),
        )

    async def query(self, subject: str, days: int) -> list[UsageAggregate]:
        start = window_start(days)
        pool = self._pool
        rows = await pool.fetch(_QUERY, subject, _utc_midnight(start), start)
        content_rows = await pool.fetch(
            _CONTENT_QUERY, subject, _utc_midnight(start), start
        )
        content: dict[tuple[date, str, str, str], dict[str, ContentMeasure]] = {}
        for row in content_rows:
            key = (row["day"], row["service"], row["method"], row["outcome"])
            content.setdefault(key, {})[row["content_type"]] = ContentMeasure(
                blocks=row["blocks"], bytes=row["bytes"], tokens_est=row["tokens_est"]
            )
        return [
            UsageAggregate(
                day=row["day"],
                service=row["service"],
                method=row["method"],
                outcome=row["outcome"],
                calls=row["calls"],
                duration_ms=row["duration_ms"],
                result_bytes=row["result_bytes"],
                result_tokens_est=row["result_tokens_est"],
                content=content.get(
                    (row["day"], row["service"], row["method"], row["outcome"]), {}
                ),
            )
            for row in rows
        ]

    async def list_subject_activity(self, days: int) -> list[SubjectActivity]:
        start = window_start(days)
        rows = await self._pool.fetch(
            _SUBJECT_ACTIVITY_QUERY, _utc_midnight(start), start
        )
        return [
            SubjectActivity(subject=row["subject"], last_seen=row["last_seen"])
            for row in rows
        ]

    async def count_activity(self, days: int) -> UsageActivityCounts:
        start = window_start(days)
        pool = self._pool
        active = await pool.fetchval(
            _ACTIVE_SUBJECTS_QUERY, _utc_midnight(start), start
        )
        rows = await pool.fetch(_SERVICE_CALLS_QUERY, _utc_midnight(start), start)
        return UsageActivityCounts(
            active_subjects=active,
            calls_by_service={row["service"]: row["calls"] for row in rows},
            users_by_service={row["service"]: row["users"] for row in rows},
        )

    async def first_activity_day(self) -> date | None:
        return await self._pool.fetchval(_FIRST_ACTIVITY_DAY_QUERY)

    async def calls_since(self, since: datetime) -> list[UsageCallCount]:
        """Return the calls recorded at or after *since*, per subject, service, method and outcome.

        Reads raw rows only. Retention keeps every row of the last
        ``retention_days`` (at least one) whole UTC days raw, so for a *since*
        within the last 24 hours no row has been folded into the daily
        rollup yet.
        """
        rows = await self._pool.fetch(_CALLS_SINCE_QUERY, since)
        return [
            UsageCallCount(
                subject=row["subject"],
                service=row["service"],
                method=row["method"],
                outcome=row["outcome"],
                calls=row["calls"],
            )
            for row in rows
        ]

    async def rollup_and_prune(self, retention_days: int) -> bool:
        """Fold raw rows older than *retention_days* UTC days into the daily rollup.

        Returns False without touching anything when retention is disabled
        (``retention_days`` 0) or another run holds the job. The usage-rollup
        CronJob calls this (usage/rollup.py) with ``concurrencyPolicy:
        Forbid``, but a run started by hand can still overlap a scheduled
        one; ``pg_try_advisory_xact_lock`` lets one through.
        A Postgres advisory lock is used rather than the shared-state store
        because the work is in Postgres already: the lock needs no second
        dependency, it is released automatically when the transaction ends or
        the process dies, and it cannot outlive the work it guards. Safety
        does not depend on the lock: the single DELETE ... RETURNING
        statement sums exactly the rows it removes, so two racing runs would
        still count each row once; the lock only avoids the duplicate scan.
        """
        if retention_days <= 0:
            return False
        cutoff = _utc_midnight(
            datetime.now(tz=UTC).date() - timedelta(days=retention_days)
        )
        async with self._pool.acquire() as conn, conn.transaction():
            if not await conn.fetchval(
                "SELECT pg_try_advisory_xact_lock($1)", _ROLLUP_LOCK_KEY
            ):
                return False
            status = await conn.execute(_ROLLUP, cutoff)
        logger.info(
            "usage.rollup_completed",
            status=status,
            cutoff=cutoff.isoformat(),
            retention_days=retention_days,
        )
        return True
