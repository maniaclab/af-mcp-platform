"""FeedbackDraftStore (issues #587, #661) against a REAL ephemeral Postgres (conftest.py's postgres_dsn): a saved draft round-trips for seven days, scoped to its owner.

The database is shared across the session, so every test uses fresh,
random subjects and asserts only on its own drafts.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import replace
from typing import TYPE_CHECKING

import asyncpg
import pytest

from af_mcp_broker.feedback import (
    DRAFT_TTL_SECONDS,
    FeedbackDraft,
    PostgresFeedbackStore,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from af_mcp_broker.feedback.drafts import FeedbackDraftStore

_DRAFT = FeedbackDraft(
    category="broken_tool",
    summary="servicex_get_structure fails",
    details="It returns a 500 after 30 s.",
    service="servicex_service",
    audit_ids=("6f1c1b4e-8f63-4c2a-9a39-2b1f5b0c1d2e",),
    client_name="claude-code",
    idempotency_key=None,
)


@pytest.fixture
async def feedback_store(postgres_dsn: str) -> AsyncIterator[PostgresFeedbackStore]:
    s = PostgresFeedbackStore(postgres_dsn)
    await s.start()
    yield s
    await s.aclose()


@pytest.fixture
def drafts(feedback_store: PostgresFeedbackStore) -> FeedbackDraftStore:
    return feedback_store.drafts()


@pytest.fixture
def subject() -> str:
    return f"sub-{uuid.uuid4()}"


async def _expire(postgres_dsn: str, draft_id: str) -> None:
    """Move *draft_id*'s expiry into the past, as if its lifetime had run out."""
    conn = await asyncpg.connect(postgres_dsn)
    try:
        await conn.execute(
            "UPDATE af_mcp_feedback_drafts SET expires_at = $2 WHERE draft_id = $1",
            draft_id,
            time.time() - 1,
        )
    finally:
        await conn.close()


async def _stored_count(postgres_dsn: str, draft_id: str) -> int:
    """Count the rows for *draft_id*, expired or not."""
    conn = await asyncpg.connect(postgres_dsn)
    try:
        count: int = await conn.fetchval(
            "SELECT count(*) FROM af_mcp_feedback_drafts WHERE draft_id = $1",
            draft_id,
        )
    finally:
        await conn.close()
    return count


def test_the_draft_lifetime_is_seven_days() -> None:
    # An unattended overnight run's draft must outlive the night.
    assert DRAFT_TTL_SECONDS == 604800


async def test_a_saved_draft_round_trips_for_its_owner(drafts, subject) -> None:
    draft_id = await drafts.save(subject, _DRAFT)

    assert await drafts.get(subject, draft_id) == _DRAFT


async def test_a_draft_expires_after_the_draft_lifetime(drafts, subject) -> None:
    before = time.time()
    await drafts.save(subject, _DRAFT)

    (saved,) = await drafts.list_own(subject)

    assert before <= saved.created_at <= time.time()
    assert saved.expires_at == pytest.approx(saved.created_at + DRAFT_TTL_SECONDS)


async def test_another_owners_draft_reads_as_missing(drafts, subject) -> None:
    draft_id = await drafts.save(subject, _DRAFT)

    assert await drafts.get(f"sub-{uuid.uuid4()}", draft_id) is None


async def test_an_unknown_draft_reads_as_missing(drafts, subject) -> None:
    assert await drafts.get(subject, "no-such-draft") is None


async def test_an_expired_draft_reads_as_missing(postgres_dsn, drafts, subject) -> None:
    draft_id = await drafts.save(subject, _DRAFT)
    await _expire(postgres_dsn, draft_id)

    assert await drafts.get(subject, draft_id) is None
    assert await drafts.list_own(subject) == ()
    assert await drafts.delete_own(subject, draft_id) is False


async def test_list_own_returns_only_the_owners_drafts_newest_first(
    drafts, subject
) -> None:
    older = await drafts.save(subject, _DRAFT)
    newer = await drafts.save(subject, replace(_DRAFT, summary="newer"))
    await drafts.save(f"sub-{uuid.uuid4()}", _DRAFT)

    listed = await drafts.list_own(subject)

    assert [d.draft_id for d in listed] == [newer, older]
    assert listed[0].draft.summary == "newer"
    assert listed[1].draft == _DRAFT


async def test_delete_own_removes_the_draft(drafts, subject) -> None:
    draft_id = await drafts.save(subject, _DRAFT)

    assert await drafts.delete_own(subject, draft_id) is True

    assert await drafts.get(subject, draft_id) is None
    assert await drafts.delete_own(subject, draft_id) is False


async def test_delete_own_leaves_another_owners_draft(drafts, subject) -> None:
    draft_id = await drafts.save(subject, _DRAFT)

    assert await drafts.delete_own(f"sub-{uuid.uuid4()}", draft_id) is False

    assert await drafts.get(subject, draft_id) == _DRAFT


async def test_saving_purges_expired_drafts(postgres_dsn, drafts, subject) -> None:
    stale = await drafts.save(subject, _DRAFT)
    await _expire(postgres_dsn, stale)

    await drafts.save(f"sub-{uuid.uuid4()}", _DRAFT)

    assert await _stored_count(postgres_dsn, stale) == 0


async def test_draft_ids_are_unguessable_and_distinct(drafts, subject) -> None:
    ids = {await drafts.save(subject, _DRAFT) for _ in range(20)}

    assert len(ids) == 20
    assert all(len(i) >= 20 for i in ids)
