"""FeedbackDraftStore (issue #587): a saved draft round-trips through shared state, scoped to its owner, for seven days."""

from __future__ import annotations

import pytest

from af_mcp_broker.feedback import DRAFT_TTL_SECONDS, FeedbackDraft
from af_mcp_broker.feedback.drafts import FeedbackDraftStore
from af_mcp_broker.shared_state import InMemorySharedState

_DRAFT = FeedbackDraft(
    category="broken_tool",
    summary="servicex_get_structure fails",
    details="It returns a 500 after 30 s.",
    service="servicex_service",
    audit_ids=("6f1c1b4e-8f63-4c2a-9a39-2b1f5b0c1d2e",),
    client_name="claude-code",
    idempotency_key=None,
)


class _RecordingSharedState(InMemorySharedState):
    def __init__(self) -> None:
        super().__init__()
        self.ttls: dict[str, float] = {}

    async def set(self, key: str, value: str, ttl_seconds: float) -> None:
        self.ttls[key] = ttl_seconds
        await super().set(key, value, ttl_seconds)


@pytest.fixture
def shared() -> _RecordingSharedState:
    return _RecordingSharedState()


async def test_a_saved_draft_round_trips_for_its_owner(shared) -> None:
    store = FeedbackDraftStore(shared)

    draft_id = await store.save("alice", _DRAFT)

    assert await store.get("alice", draft_id) == _DRAFT


async def test_a_draft_is_kept_for_the_draft_lifetime(shared) -> None:
    await FeedbackDraftStore(shared).save("alice", _DRAFT)

    assert list(shared.ttls.values()) == [DRAFT_TTL_SECONDS]


def test_the_draft_lifetime_is_seven_days() -> None:
    # An unattended overnight run's draft must outlive the night.
    assert DRAFT_TTL_SECONDS == 604800


async def test_another_owners_draft_reads_as_missing(shared) -> None:
    store = FeedbackDraftStore(shared)
    draft_id = await store.save("alice", _DRAFT)

    assert await store.get("bob", draft_id) is None


async def test_a_deleted_draft_reads_as_missing(shared) -> None:
    store = FeedbackDraftStore(shared)
    draft_id = await store.save("alice", _DRAFT)

    await store.delete(draft_id)

    assert await store.get("alice", draft_id) is None


async def test_draft_ids_are_unguessable_and_distinct(shared) -> None:
    store = FeedbackDraftStore(shared)

    ids = {await store.save("alice", _DRAFT) for _ in range(20)}

    assert len(ids) == 20
    assert all(len(i) >= 20 for i in ids)
