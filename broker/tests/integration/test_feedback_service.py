"""The feedback service layer (#587) against a REAL ephemeral Postgres (conftest.py's postgres_dsn): scope comes from the authenticated principal, never from an argument.

The database is shared across the session, so every test uses fresh,
random subjects and asserts only on its own reports.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import TYPE_CHECKING

import asyncpg
import pytest
import structlog.testing
from shared_state_helpers import DownSharedState

from af_mcp_broker.audit import AuditRecord
from af_mcp_broker.authorization import EntitlementPolicy
from af_mcp_broker.config import NotificationChannelConfig
from af_mcp_broker.feedback import (
    FeedbackConflictError,
    FeedbackDraft,
    FeedbackDraftNotFoundError,
    FeedbackForbiddenError,
    FeedbackNotFoundError,
    FeedbackNotify,
    FeedbackRateLimitedError,
    FeedbackService,
    FeedbackValidationError,
    TriageUpdate,
)
from af_mcp_broker.feedback import service as service_module
from af_mcp_broker.feedback.store import PostgresFeedbackStore
from af_mcp_broker.notifications.delivery import Notifier
from af_mcp_broker.notifications.outbox import OutboxMessage
from af_mcp_broker.notifications.store import PostgresNotificationStore
from af_mcp_broker.shared_state import InMemorySharedState, SharedState
from af_mcp_broker.usage import InMemoryUsageStore

if TYPE_CHECKING:
    from collections.abc import Callable

    from af_mcp_broker.principal import Principal


@pytest.fixture
async def store(postgres_pool: asyncpg.Pool) -> PostgresFeedbackStore:
    # The notification store creates the outbox the inbox's announcements
    # are written to, as start_notifications does before the inbox starts.
    await PostgresNotificationStore(postgres_pool).start()
    s = PostgresFeedbackStore(postgres_pool)
    await s.start()
    return s


def _service(
    store: PostgresFeedbackStore,
    submit_interval_seconds: int,
    shared_state: SharedState | None = None,
    notify: FeedbackNotify | None = None,
    usage_store: InMemoryUsageStore | None = None,
) -> FeedbackService:
    policy = EntitlementPolicy(
        group_permissions={
            "triage": ["manage_feedback"],
            "__authenticated__": ["report_feedback"],
        }
    )
    return FeedbackService(
        store,
        policy,
        shared_state or InMemorySharedState(),
        broker_version="9.9.9",
        service_names=frozenset({"servicex_service", "gateway_service"}),
        submit_interval_seconds=submit_interval_seconds,
        usage_store=usage_store or InMemoryUsageStore(),
        notify=notify,
    )


@pytest.fixture
def usage_store() -> InMemoryUsageStore:
    """The usage store the service resolves a report's cited audit_ids in."""
    return InMemoryUsageStore()


@pytest.fixture
def service(
    store: PostgresFeedbackStore, usage_store: InMemoryUsageStore
) -> FeedbackService:
    """No submission limit, so a test may file several reports as one user."""
    return _service(store, submit_interval_seconds=0, usage_store=usage_store)


@pytest.fixture
def limited(store: PostgresFeedbackStore) -> FeedbackService:
    """One report per user every 10 minutes, the chart's default."""
    return _service(store, submit_interval_seconds=600)


@pytest.fixture
def user(make_principal: Callable[..., Principal]) -> Callable[..., Principal]:
    """A fresh principal with a random subject, so tests never share reports."""

    def _make(**overrides: object) -> Principal:
        return make_principal(subject=f"sub-{uuid.uuid4()}", **overrides)

    return _make


def _draft(**overrides: object) -> FeedbackDraft:
    fields: dict[str, object] = {
        "category": "broken_tool",
        "summary": "servicex_get_structure fails",
        "details": "It returns a 500 after 30 s.",
        "service": "servicex_service",
        "audit_ids": (str(uuid.uuid4()),),
        "client_name": "claude-code",
        "idempotency_key": None,
    }
    fields.update(overrides)
    return FeedbackDraft(**fields)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Submission
# ---------------------------------------------------------------------------


async def test_submit_owns_the_report_by_the_callers_subject(service, user) -> None:
    alice = user()
    draft = _draft()

    report = await service.submit(alice, draft, via="human")

    assert report.reporter_subject == alice.subject
    assert report.status == "submitted"
    assert report.summary == draft.summary
    assert report.audit_ids == draft.audit_ids
    assert report.context == {
        "broker_version": "9.9.9",
        "client_name": "claude-code",
        "calls": [{"audit_id": draft.audit_ids[0]}],
    }
    uuid.UUID(report.report_id)


def _usage_record(subject: str, **overrides: object) -> AuditRecord:
    fields: dict[str, object] = {
        "subject": subject,
        "uid": None,
        "permission": "use_servicex",
        "target": "servicex_service",
        "action": "servicex_get_structure",
        "action_type": "read",
        "args_summary": "dataset=SECRET-ARGUMENT",
        "timestamp": time.time(),
        "request_id": "req-1",
        "mcp_service": "servicex_service",
        "outcome": "error",
        "duration_ms": 30000.0,
        "error": "SECRET-RESULT-TEXT",
    }
    fields.update(overrides)
    return AuditRecord(**fields)  # type: ignore[arg-type]


async def test_submit_attaches_what_the_broker_recorded_of_each_cited_call(
    service, usage_store, user
) -> None:
    alice = user()
    known = _usage_record(alice.subject)
    await usage_store.record(known)
    unknown = str(uuid.uuid4())

    report = await service.submit(
        alice, _draft(audit_ids=(known.audit_id, unknown)), via="agent"
    )

    assert report.context["calls"] == [
        {
            "audit_id": known.audit_id,
            "tool": "servicex_get_structure",
            "service": "servicex_service",
            "outcome": "error",
            "duration_ms": 30000.0,
            "request_id": "req-1",
        },
        {"audit_id": unknown},
    ]
    assert "SECRET" not in json.dumps(report.context)
    assert report.audit_ids == (known.audit_id, unknown)


async def test_submit_does_not_resolve_another_users_call(
    service, usage_store, user
) -> None:
    others = _usage_record(user().subject)
    await usage_store.record(others)

    report = await service.submit(
        user(), _draft(audit_ids=(others.audit_id,)), via="human"
    )

    assert report.context["calls"] == [{"audit_id": others.audit_id}]


async def test_a_usage_store_failure_does_not_fail_the_submission(store, user) -> None:
    class _Broken(InMemoryUsageStore):
        async def get_event(self, audit_id):  # type: ignore[no-untyped-def]
            raise OSError("usage store down")

    service = _service(store, submit_interval_seconds=0, usage_store=_Broken())
    draft = _draft()

    with structlog.testing.capture_logs() as logs:
        report = await service.submit(user(), draft, via="human")

    assert report.context["calls"] == [{"audit_id": draft.audit_ids[0]}]
    assert [
        (log["log_level"], log["error"])
        for log in logs
        if log["event"] == "feedback.call_lookup_failed"
    ] == [("warning", "usage store down")]


async def test_resubmitting_with_the_same_idempotency_key_returns_the_first(
    service, user
) -> None:
    alice = user()

    first = await service.submit(alice, _draft(idempotency_key="k-1"), via="human")
    second = await service.submit(
        alice, _draft(idempotency_key="k-1", summary="a retry"), via="human"
    )

    assert second.report_id == first.report_id
    assert second.summary == first.summary
    assert [r.report_id for r in (await service.list_own(alice)).reports] == [
        first.report_id
    ]


async def test_the_same_idempotency_key_from_another_user_is_a_new_report(
    service, user
) -> None:
    first = await service.submit(user(), _draft(idempotency_key="shared"), via="human")
    second = await service.submit(user(), _draft(idempotency_key="shared"), via="human")
    assert second.report_id != first.report_id


async def test_submit_refuses_a_service_that_is_not_registered(service, user) -> None:
    with pytest.raises(FeedbackValidationError, match="no_such_service"):
        await service.submit(user(), _draft(service="no_such_service"), via="human")


async def test_submit_accepts_a_report_about_no_particular_service(
    service, user
) -> None:
    report = await service.submit(user(), _draft(service=None), via="human")
    assert report.service is None


async def test_user_functions_refuse_a_caller_without_report_feedback(
    service, user
) -> None:
    alice = user()
    report = await service.submit(alice, _draft(), via="human")
    narrowed = user(token_id="pat-1", permission_grant=frozenset({"read_data"}))

    with pytest.raises(FeedbackForbiddenError):
        await service.submit(narrowed, _draft(), via="human")
    with pytest.raises(FeedbackForbiddenError):
        await service.list_own(narrowed)
    with pytest.raises(FeedbackForbiddenError):
        await service.get_own(narrowed, report.report_id)
    with pytest.raises(FeedbackForbiddenError):
        await service.add_own_followup(narrowed, report.report_id, "x", via="human")


async def test_submit_validates_the_draft(service, user) -> None:
    with pytest.raises(FeedbackValidationError):
        await service.submit(user(), _draft(category="feature_request"), via="human")


# ---------------------------------------------------------------------------
# The reporter's own scope
# ---------------------------------------------------------------------------


async def test_another_users_report_looks_missing(service, user) -> None:
    """Indistinguishable from an id that does not exist."""
    alice, mallory = user(), user()
    report = await service.submit(alice, _draft(), via="human")

    with pytest.raises(FeedbackNotFoundError) as other:
        await service.get_own(mallory, report.report_id)
    with pytest.raises(FeedbackNotFoundError) as missing:
        await service.get_own(mallory, str(uuid.uuid4()))
    with pytest.raises(FeedbackNotFoundError) as malformed:
        await service.get_own(mallory, "not-a-uuid")

    assert str(other.value) == str(missing.value) == str(malformed.value)


async def test_list_own_returns_only_the_callers_reports_newest_first(
    service, user
) -> None:
    alice, bob = user(), user()
    older = await service.submit(alice, _draft(summary="older"), via="human")
    newer = await service.submit(alice, _draft(summary="newer"), via="human")
    await service.submit(bob, _draft(), via="human")

    listed = (await service.list_own(alice)).reports

    assert [r.report_id for r in listed] == [newer.report_id, older.report_id]


async def test_list_own_filters_by_status(service, user) -> None:
    alice = user()
    await service.submit(alice, _draft(), via="human")
    assert (await service.list_own(alice, status="resolved")).reports == ()


async def _finish(service, manager, report_id: str, status: str = "resolved") -> None:
    await service.triage_update(
        manager, report_id, TriageUpdate(status=status), via="human"
    )


async def test_list_own_filters_by_state_and_counts_both(service, user) -> None:
    alice, manager = user(), user(groups=["triage"])
    active_report = await service.submit(alice, _draft(summary="open"), via="human")
    done = await service.submit(alice, _draft(summary="done"), via="human")
    await _finish(service, manager, done.report_id)

    active = await service.list_own(alice, state="active")
    finished = await service.list_own(alice, state="finished")
    every = await service.list_own(alice)

    assert [r.report_id for r in active.reports] == [active_report.report_id]
    assert [r.report_id for r in finished.reports] == [done.report_id]
    assert len(every.reports) == 2
    for page in (active, finished, every):
        assert (page.active_count, page.finished_count) == (1, 1)


async def test_list_own_says_whether_another_page_follows(service, user) -> None:
    alice = user()
    reports = [
        await service.submit(alice, _draft(summary=f"r{i}"), via="human")
        for i in range(3)
    ]
    newest_first = [r.report_id for r in reversed(reports)]

    first = await service.list_own(alice, limit=2)
    last = await service.list_own(alice, limit=2, offset=2)

    assert [r.report_id for r in first.reports] == newest_first[:2]
    assert first.has_more is True
    assert [r.report_id for r in last.reports] == newest_first[2:]
    assert last.has_more is False


async def test_an_unknown_state_is_refused(service, user) -> None:
    with pytest.raises(FeedbackValidationError, match="Unknown state 'all'"):
        await service.list_own(user(), state="all")
    with pytest.raises(FeedbackValidationError, match="Unknown state 'all'"):
        await service.triage_list(user(groups=["triage"]), state="all")


async def test_a_followup_on_another_users_report_looks_missing(service, user) -> None:
    alice, mallory = user(), user()
    report = await service.submit(alice, _draft(), via="human")

    with pytest.raises(FeedbackNotFoundError):
        await service.add_own_followup(mallory, report.report_id, "me too", via="human")

    assert (await service.get_own(alice, report.report_id)).followups == ()


async def test_the_reporter_sees_their_followups_but_no_triage_internals(
    service, user
) -> None:
    alice, manager = user(), user(groups=["triage"])
    report = await service.submit(alice, _draft(), via="human")
    await service.add_own_followup(
        alice, report.report_id, "It happens daily.", via="human"
    )
    await service.triage_update(
        manager,
        report.report_id,
        TriageUpdate(
            status="acknowledged",
            classification="servicex-client",
            internal_note="Probably the ServiceX download bug.",
            followup="Thanks, we are looking into it.",
        ),
        via="human",
    )

    seen = await service.get_own(alice, report.report_id)

    assert seen.status == "acknowledged"
    assert [f.body for f in seen.followups] == [
        "It happens daily.",
        "Thanks, we are looking into it.",
    ]
    assert seen.classification is None
    assert seen.history == ()


async def test_every_entry_records_the_surface_it_was_written_through(
    service, user
) -> None:
    """The adapter names the surface: a report sent by an agent, a reply from the portal."""
    alice, manager = user(), user(groups=["triage"])
    report = await service.submit(alice, _draft(), via="agent")
    await service.add_own_followup(
        alice, report.report_id, "It happens daily.", via="agent"
    )
    await service.triage_update(
        manager,
        report.report_id,
        TriageUpdate(
            status="acknowledged",
            internal_note="Probably the ServiceX download bug.",
            followup="Thanks, we are looking into it.",
        ),
        via="human",
    )

    seen = await service.triage_get(manager, report.report_id)

    assert report.via == "agent"
    assert seen.via == "agent"
    assert [(f.author_role, f.internal, f.via) for f in seen.followups] == [
        ("reporter", False, "agent"),
        ("manager", True, "human"),
        ("manager", False, "human"),
    ]
    assert [(h.field, h.via) for h in seen.history] == [
        ("followup", "agent"),
        ("status", "human"),
        ("internal_note", "human"),
        ("followup", "human"),
    ]


async def test_a_draft_sent_from_the_portal_is_recorded_as_written_there(
    service, user
) -> None:
    alice = user()
    draft_id = await service.save_draft(alice, _draft())

    report = await service.submit_draft(alice, draft_id, _draft(), via="human")

    assert report.via == "human"


@pytest.mark.parametrize(
    "table",
    [
        "af_mcp_feedback_reports",
        "af_mcp_feedback_followups",
        "af_mcp_feedback_history",
    ],
)
@pytest.mark.parametrize(
    ("value", "error"),
    [
        (None, asyncpg.NotNullViolationError),
        ("robot", asyncpg.CheckViolationError),
    ],
)
async def test_the_database_refuses_an_entry_without_a_known_surface(
    service, user, postgres_dsn, table, value, error
) -> None:
    """Every row says how it was written: the column is NOT NULL and holds only agent or human."""
    alice = user()
    report = await service.submit(alice, _draft(), via="agent")
    await service.add_own_followup(alice, report.report_id, "More.", via="agent")
    conn = await asyncpg.connect(postgres_dsn)
    try:
        with pytest.raises(error):
            await conn.execute(
                f"UPDATE {table} SET via = $2 WHERE report_id = $1",
                uuid.UUID(report.report_id),
                value,
            )
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# Feedback managers
# ---------------------------------------------------------------------------


async def test_triage_functions_refuse_a_caller_without_manage_feedback(
    service, user
) -> None:
    report = await service.submit(user(), _draft(), via="human")
    with pytest.raises(FeedbackForbiddenError):
        await service.triage_get(user(), report.report_id)


async def test_a_pat_with_manage_feedback_may_triage(service, user) -> None:
    """Agents hold PATs, so triage through an agent must work."""
    report = await service.submit(user(), _draft(), via="human")
    pat_manager = user(groups=["triage"], token_id="pat-1")

    seen = await service.triage_get(pat_manager, report.report_id)

    assert seen.report_id == report.report_id


async def test_triage_functions_refuse_a_pat_narrowed_without_manage_feedback(
    service, user
) -> None:
    """The service layer checks again, so a future caller that skips the
    middleware (a new /v1 route) cannot skip the check."""
    report = await service.submit(user(), _draft(), via="human")
    pat_manager = user(
        groups=["triage"],
        token_id="pat-1",
        permission_grant=frozenset({"report_feedback"}),
    )

    with pytest.raises(FeedbackForbiddenError):
        await service.triage_get(pat_manager, report.report_id)
    with pytest.raises(FeedbackForbiddenError):
        await service.triage_list(pat_manager)
    with pytest.raises(FeedbackForbiddenError):
        await service.triage_update(
            pat_manager, report.report_id, TriageUpdate(status="closed"), via="human"
        )


async def test_triage_list_reporter_argument_only_narrows(service, user) -> None:
    alice, bob, manager = user(), user(), user(groups=["triage"])
    a = await service.submit(alice, _draft(), via="human")
    b = await service.submit(bob, _draft(), via="human")

    narrowed = await service.triage_list(manager, reporter=alice.subject)
    everything = await service.triage_list(manager, limit=100)

    assert [r.report_id for r in narrowed.reports] == [a.report_id]
    assert {a.report_id, b.report_id} <= {r.report_id for r in everything.reports}


async def test_triage_list_counts_active_and_finished_within_the_other_filters(
    service, user
) -> None:
    alice, manager = user(), user(groups=["triage"])
    await service.submit(alice, _draft(), via="human")
    done = await service.submit(alice, _draft(), via="human")
    await _finish(service, manager, done.report_id, status="closed")

    finished = await service.triage_list(
        manager, reporter=alice.subject, state="finished"
    )

    assert [r.report_id for r in finished.reports] == [done.report_id]
    assert (finished.active_count, finished.finished_count) == (1, 1)
    assert finished.has_more is False


async def test_triage_update_records_history_and_never_touches_the_submission(
    service, user
) -> None:
    alice, manager = user(), user(groups=["triage"])
    report = await service.submit(alice, _draft(), via="human")

    await service.triage_update(
        manager,
        report.report_id,
        TriageUpdate(
            status="forwarded",
            add_external_link="https://github.com/example-org/example/issues/7",
        ),
        via="human",
    )
    seen = await service.triage_get(manager, report.report_id)

    assert seen.status == "forwarded"
    assert seen.external_links == ("https://github.com/example-org/example/issues/7",)
    assert (seen.summary, seen.details, seen.audit_ids) == (
        report.summary,
        report.details,
        report.audit_ids,
    )
    assert [
        (h.actor_subject, h.field, h.old_value, h.new_value) for h in seen.history
    ] == [
        (manager.subject, "status", "submitted", "forwarded"),
        (
            manager.subject,
            "external_link",
            None,
            "https://github.com/example-org/example/issues/7",
        ),
    ]


async def test_admin_sees_internal_notes(service, user) -> None:
    manager = user(groups=["triage"])
    report = await service.submit(user(), _draft(), via="human")
    await service.triage_update(
        manager, report.report_id, TriageUpdate(internal_note="dup of #12"), via="human"
    )

    seen = await service.triage_get(manager, report.report_id)

    assert [(f.body, f.internal, f.author_role) for f in seen.followups] == [
        ("dup of #12", True, "manager")
    ]


async def test_triage_update_refuses_a_report_changed_since_it_was_read(
    service, user
) -> None:
    alice, manager = user(), user(groups=["triage"])
    report = await service.submit(alice, _draft(), via="human")
    seen = await service.triage_get(manager, report.report_id)
    await service.add_own_followup(
        alice, report.report_id, "It fails for MC too.", via="human"
    )

    with pytest.raises(FeedbackConflictError, match="changed since you loaded it"):
        await service.triage_update(
            manager,
            report.report_id,
            TriageUpdate(status="acknowledged", expected_updated_at=seen.updated_at),
            via="human",
        )
    unchanged = await service.triage_get(manager, report.report_id)
    assert unchanged.status == "submitted"
    assert [h.field for h in unchanged.history] == ["followup"]


async def test_triage_update_applies_when_the_report_is_unchanged(
    service, user
) -> None:
    manager = user(groups=["triage"])
    report = await service.submit(user(), _draft(), via="human")
    seen = await service.triage_get(manager, report.report_id)

    updated = await service.triage_update(
        manager,
        report.report_id,
        TriageUpdate(status="acknowledged", expected_updated_at=seen.updated_at),
        via="human",
    )

    assert updated.status == "acknowledged"


async def test_triage_corrects_the_service_and_history_keeps_the_reporters(
    service, user
) -> None:
    alice, manager = user(), user(groups=["triage"])
    report = await service.submit(
        alice, _draft(service="servicex_service"), via="human"
    )

    await service.triage_update(
        manager, report.report_id, TriageUpdate(service="gateway_service"), via="human"
    )
    seen = await service.triage_get(manager, report.report_id)
    listed = await service.triage_list(
        manager, reporter=alice.subject, service="gateway_service"
    )

    assert seen.service == "gateway_service"
    assert [r.report_id for r in listed.reports] == [report.report_id]
    assert [
        (h.actor_subject, h.field, h.old_value, h.new_value) for h in seen.history
    ] == [(manager.subject, "service", "servicex_service", "gateway_service")]
    assert (await service.get_own(alice, report.report_id)).service == (
        "gateway_service"
    )


async def test_triage_corrects_the_service_to_none_with_an_empty_string(
    service, user
) -> None:
    manager = user(groups=["triage"])
    report = await service.submit(
        user(), _draft(service="servicex_service"), via="human"
    )

    await service.triage_update(
        manager, report.report_id, TriageUpdate(service=""), via="human"
    )
    seen = await service.triage_get(manager, report.report_id)

    assert seen.service is None
    assert [(h.field, h.old_value, h.new_value) for h in seen.history] == [
        ("service", "servicex_service", None)
    ]


async def test_triage_setting_the_same_service_records_no_history(
    service, user
) -> None:
    manager = user(groups=["triage"])
    report = await service.submit(
        user(), _draft(service="servicex_service"), via="human"
    )

    await service.triage_update(
        manager, report.report_id, TriageUpdate(service="servicex_service"), via="human"
    )
    seen = await service.triage_get(manager, report.report_id)

    assert seen.history == ()


async def test_triage_refuses_a_service_that_is_not_registered(service, user) -> None:
    manager = user(groups=["triage"])
    report = await service.submit(
        user(), _draft(service="servicex_service"), via="human"
    )

    with pytest.raises(FeedbackValidationError) as excinfo:
        await service.triage_update(
            manager, report.report_id, TriageUpdate(service="af-credmon"), via="human"
        )
    assert excinfo.value.detail == (
        "Unknown service 'af-credmon'; use a service name from "
        "af_list_mcp_servers, or an empty string for no particular service."
    )
    unchanged = await service.triage_get(manager, report.report_id)
    assert unchanged.service == "servicex_service"
    assert unchanged.history == ()


async def test_a_service_correction_to_a_report_changed_since_it_was_read_is_refused(
    service, user
) -> None:
    alice, manager = user(), user(groups=["triage"])
    report = await service.submit(
        alice, _draft(service="servicex_service"), via="human"
    )
    seen = await service.triage_get(manager, report.report_id)
    await service.add_own_followup(
        alice, report.report_id, "It fails for MC too.", via="human"
    )

    with pytest.raises(FeedbackConflictError):
        await service.triage_update(
            manager,
            report.report_id,
            TriageUpdate(
                service="gateway_service", expected_updated_at=seen.updated_at
            ),
            via="human",
        )
    unchanged = await service.triage_get(manager, report.report_id)
    assert unchanged.service == "servicex_service"


async def test_triage_update_of_a_missing_report_is_not_found(service, user) -> None:
    with pytest.raises(FeedbackNotFoundError):
        await service.triage_update(
            user(groups=["triage"]),
            str(uuid.uuid4()),
            TriageUpdate(status="closed"),
            via="human",
        )


# ---------------------------------------------------------------------------
# Submission limit
# ---------------------------------------------------------------------------


async def test_a_second_report_within_the_interval_is_refused(limited, user) -> None:
    alice = user()
    await limited.submit(alice, _draft(), via="human")

    with pytest.raises(FeedbackRateLimitedError) as excinfo:
        await limited.submit(alice, _draft(summary="another problem"), via="human")

    assert 0 < excinfo.value.retry_after_seconds <= 600
    assert excinfo.value.detail == (
        "Only one feedback report can be sent every 10 minutes; add new "
        "findings to your last report as a follow-up instead."
    )
    assert len((await limited.list_own(alice)).reports) == 1


async def test_check_can_submit_refuses_before_anything_is_stored(
    limited, user
) -> None:
    """The MCP tool asks it before showing the confirmation."""
    alice = user()
    await limited.check_can_submit(alice, _draft())
    await limited.submit(alice, _draft(), via="human")

    with pytest.raises(FeedbackRateLimitedError):
        await limited.check_can_submit(alice, _draft(summary="another problem"))


async def test_a_retry_with_the_same_idempotency_key_is_not_refused(
    limited, user
) -> None:
    alice = user()
    first = await limited.submit(alice, _draft(idempotency_key="form-1"), via="human")

    await limited.check_can_submit(alice, _draft(idempotency_key="form-1"))
    again = await limited.submit(alice, _draft(idempotency_key="form-1"), via="human")

    assert again.report_id == first.report_id


async def test_the_limit_is_per_user(limited, user) -> None:
    await limited.submit(user(), _draft(), via="human")

    await limited.submit(user(), _draft(), via="human")


async def test_followups_are_not_limited(limited, user) -> None:
    alice = user()
    report = await limited.submit(alice, _draft(), via="human")

    await limited.add_own_followup(alice, report.report_id, "first", via="human")
    await limited.add_own_followup(alice, report.report_id, "second", via="human")


async def test_an_interval_of_zero_means_no_limit(service, user) -> None:
    alice = user()

    await service.submit(alice, _draft(), via="human")
    await service.submit(alice, _draft(summary="another problem"), via="human")

    assert len((await service.list_own(alice)).reports) == 2


async def test_an_unreachable_store_degrades_the_limit_to_this_replica(
    store, user
) -> None:
    """Submissions keep working, still limited, and the outage is logged."""
    service = _service(
        store, submit_interval_seconds=600, shared_state=DownSharedState()
    )
    alice = user()

    with structlog.testing.capture_logs() as logs:
        await service.submit(alice, _draft(), via="human")
        with pytest.raises(FeedbackRateLimitedError):
            await service.submit(alice, _draft(summary="another problem"), via="human")

    assert any(entry["event"] == "feedback.shared_state_unavailable" for entry in logs)


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------


@pytest.fixture
def notifying(store, monkeypatch) -> Callable[..., FeedbackService]:
    """A service announcing new reports on a Slack and a Mattermost channel."""
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_OPS", "https://hooks.example/ops")
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_CERN", "https://chat.example/cern")
    channels = {
        "ops": NotificationChannelConfig(name="ops", type="slack"),
        "cern": NotificationChannelConfig(name="cern", type="mattermost"),
    }

    def _make(
        events: frozenset[str] = frozenset({"submitted"}),
        portal_url: str = "https://portal.example.org",
        submit_interval_seconds: int = 0,
        include_reporter: bool = False,
    ) -> FeedbackService:
        return _service(
            store,
            submit_interval_seconds=submit_interval_seconds,
            notify=FeedbackNotify(
                notifier=Notifier(channels),
                channels=("ops", "cern"),
                events=events,
                portal_url=portal_url,
                include_reporter=include_reporter,
            ),
        )

    return _make


async def _outbox_texts(postgres_dsn: str, report_id: str) -> dict[str, str]:
    conn = await asyncpg.connect(postgres_dsn)
    try:
        rows = await conn.fetch(
            "SELECT channel, text FROM af_mcp_notification_outbox "
            "WHERE text LIKE '%' || $1 || '%'",
            report_id,
        )
    finally:
        await conn.close()
    return {row["channel"]: row["text"] for row in rows}


async def test_a_new_report_is_enqueued_once_per_channel(
    notifying, user, postgres_dsn
) -> None:
    report = await notifying().submit(user(), _draft(), via="human")

    texts = await _outbox_texts(postgres_dsn, report.report_id)

    assert sorted(texts) == ["cern", "ops"]
    assert texts["ops"] == (
        "*New feedback report*\n"
        "*Category:* broken_tool\n"
        "*Service:* servicex_service\n"
        "*Via:* human\n"
        f"*Report:* {report.report_id}\n"
        "*Status:* submitted\n"
        "> servicex_get_structure fails\n"
        f"<https://portal.example.org/triage/?report={report.report_id}"
        "|Open in Triage>"
    )
    assert "**Category:** broken\\_tool" in texts["cern"]


@pytest.mark.parametrize("via", ["agent", "human"])
async def test_a_new_reports_notice_says_how_it_was_written(
    notifying, user, postgres_dsn, via: str
) -> None:
    report = await notifying().submit(user(), _draft(), via=via)

    texts = await _outbox_texts(postgres_dsn, report.report_id)

    assert f"*Via:* {via}\n" in texts["ops"]
    assert f"**Via:** {via}" in texts["cern"]


async def test_the_reporter_is_not_named_by_default(
    notifying, user, postgres_dsn
) -> None:
    report = await notifying().submit(
        user(display_name="Ada Example"), _draft(), via="human"
    )

    texts = await _outbox_texts(postgres_dsn, report.report_id)

    assert "Reporter" not in texts["ops"]
    assert "Ada Example" not in texts["ops"]


async def test_the_reporter_is_named_when_the_deployment_allows_it(
    notifying, user, postgres_dsn
) -> None:
    report = await notifying(include_reporter=True).submit(
        user(display_name="Ada <!channel> Example"), _draft(), via="human"
    )

    texts = await _outbox_texts(postgres_dsn, report.report_id)

    # A display name is user-editable text, so it is escaped like any value.
    assert "*Reporter:* Ada &lt;!channel&gt; Example" in texts["ops"]
    assert "**Reporter:** Ada \\<\\!channel\\> Example" in texts["cern"]


async def test_a_reporter_without_a_display_name_is_named_by_subject(
    notifying, user, postgres_dsn
) -> None:
    alice = user()
    report = await notifying(include_reporter=True).submit(alice, _draft(), via="human")

    texts = await _outbox_texts(postgres_dsn, report.report_id)

    assert f"*Reporter:* {alice.subject}" in texts["ops"]


async def test_without_a_portal_url_the_notice_has_no_link(
    notifying, user, postgres_dsn
) -> None:
    report = await notifying(portal_url="").submit(user(), _draft(), via="human")

    texts = await _outbox_texts(postgres_dsn, report.report_id)

    assert "?report=" not in texts["ops"]
    assert f"*Report:* {report.report_id}" in texts["ops"]


async def test_a_retried_submission_is_not_announced_again(
    notifying, user, postgres_dsn
) -> None:
    service = notifying()
    alice = user()
    first = await service.submit(alice, _draft(idempotency_key="form-1"), via="human")
    await service.submit(alice, _draft(idempotency_key="form-1"), via="human")

    conn = await asyncpg.connect(postgres_dsn)
    try:
        count = await conn.fetchval(
            "SELECT count(*) FROM af_mcp_feedback_reports r, "
            "af_mcp_notification_outbox o WHERE r.report_id = $1 "
            "AND o.text LIKE '%' || r.report_id::text || '%'",
            uuid.UUID(first.report_id),
        )
    finally:
        await conn.close()
    assert count == 2  # one per channel, once


async def test_without_the_submitted_event_nothing_is_enqueued(
    notifying, user, postgres_dsn
) -> None:
    report = await notifying(events=frozenset()).submit(user(), _draft(), via="human")

    assert await _outbox_texts(postgres_dsn, report.report_id) == {}


async def test_a_failing_announcement_stores_no_report(store, user) -> None:
    """A report and its announcement commit in one transaction, on the inbox's connection: an outbox insert that fails leaves no report."""
    alice = user()

    # Postgres refuses a NUL character in text, so the outbox insert fails
    # after the report row was written in the same transaction.
    with pytest.raises(asyncpg.PostgresError):
        await store.insert_report(
            reporter_subject=alice.subject,
            category="broken_tool",
            service=None,
            summary="s",
            details="d",
            audit_ids=(),
            context={},
            idempotency_key=None,
            via="human",
            notifications=lambda _report_id: [
                OutboxMessage(channel="ops", source="feedback.submitted", text="\x00")
            ],
        )

    page = await store.list_own_reports(
        alice.subject, status=None, state=None, limit=10, offset=0
    )
    assert page.reports == ()


async def test_a_refused_submission_is_not_announced(notifying, user) -> None:
    service = notifying(submit_interval_seconds=600)
    alice = user()
    await service.submit(alice, _draft(), via="human")

    with pytest.raises(FeedbackRateLimitedError):
        await service.submit(alice, _draft(summary="another problem"), via="human")

    assert len((await service.list_own(alice)).reports) == 1


# ---------------------------------------------------------------------------
# Drafts: a report an agent prepared for the user to send from the portal
# ---------------------------------------------------------------------------


async def test_a_saved_draft_is_returned_to_its_owner(service, user) -> None:
    alice = user()
    draft = _draft()

    draft_id = await service.save_draft(alice, draft)

    assert await service.get_draft(alice, draft_id) == draft


async def test_another_users_draft_looks_missing(service, user) -> None:
    draft_id = await service.save_draft(user(), _draft())

    with pytest.raises(FeedbackDraftNotFoundError):
        await service.get_draft(user(), draft_id)


async def test_an_unknown_draft_is_not_found(service, user) -> None:
    with pytest.raises(FeedbackDraftNotFoundError):
        await service.get_draft(user(), "no-such-draft")


async def test_save_draft_validates_like_submit(service, user) -> None:
    with pytest.raises(FeedbackValidationError):
        await service.save_draft(user(), _draft(category="question"))


async def test_save_draft_refuses_a_caller_without_report_feedback(store, user) -> None:
    service = FeedbackService(
        store,
        EntitlementPolicy(group_permissions={"triage": ["manage_feedback"]}),
        InMemorySharedState(),
        broker_version="9.9.9",
        service_names=frozenset(),
        submit_interval_seconds=0,
        usage_store=InMemoryUsageStore(),
    )

    with pytest.raises(FeedbackForbiddenError):
        await service.save_draft(user(), _draft(service=None))


async def test_submit_draft_stores_the_edited_text_with_the_agents_client(
    service, user
) -> None:
    alice = user()
    draft_id = await service.save_draft(alice, _draft(client_name="claude-code"))

    report = await service.submit_draft(
        alice,
        draft_id,
        _draft(summary="Edited in the portal", client_name=None),
        via="human",
    )

    assert report.summary == "Edited in the portal"
    assert report.context["client_name"] == "claude-code"


async def test_a_submitted_draft_is_gone(service, user) -> None:
    alice = user()
    draft_id = await service.save_draft(alice, _draft())

    await service.submit_draft(alice, draft_id, _draft(), via="human")

    with pytest.raises(FeedbackDraftNotFoundError):
        await service.get_draft(alice, draft_id)


async def test_submitting_one_draft_twice_stores_one_report(
    service, user, postgres_dsn
) -> None:
    """Two portal tabs sending one draft: the draft's idempotency key makes the second return the first report."""
    alice = user()
    draft_id = await service.save_draft(alice, _draft())
    conn = await asyncpg.connect(postgres_dsn)
    try:
        stored = await conn.fetchrow(
            "SELECT * FROM af_mcp_feedback_drafts WHERE draft_id = $1", draft_id
        )
        first = await service.submit_draft(alice, draft_id, _draft(), via="human")
        # The second tab read the draft before the first send deleted it.
        await conn.execute(
            "INSERT INTO af_mcp_feedback_drafts SELECT * FROM "
            "jsonb_populate_record(NULL::af_mcp_feedback_drafts, $1::jsonb)",
            json.dumps(dict(stored)),
        )
    finally:
        await conn.close()
    second = await service.submit_draft(alice, draft_id, _draft(), via="human")

    assert second.report_id == first.report_id


async def test_another_user_cannot_submit_a_draft(service, user) -> None:
    draft_id = await service.save_draft(user(), _draft())

    with pytest.raises(FeedbackDraftNotFoundError):
        await service.submit_draft(user(), draft_id, _draft(), via="human")


async def _expire_draft(postgres_dsn: str, draft_id: str) -> None:
    conn = await asyncpg.connect(postgres_dsn)
    try:
        await conn.execute(
            "UPDATE af_mcp_feedback_drafts SET expires_at = $2 WHERE draft_id = $1",
            draft_id,
            time.time() - 1,
        )
    finally:
        await conn.close()


async def test_an_expired_draft_is_not_found(service, user, postgres_dsn) -> None:
    alice = user()
    draft_id = await service.save_draft(alice, _draft())
    await _expire_draft(postgres_dsn, draft_id)

    with pytest.raises(FeedbackDraftNotFoundError):
        await service.get_draft(alice, draft_id)
    with pytest.raises(FeedbackDraftNotFoundError):
        await service.submit_draft(alice, draft_id, _draft(), via="human")
    assert await service.list_drafts(alice) == ()


async def test_list_drafts_returns_the_callers_drafts_newest_first(
    service, user
) -> None:
    alice = user()
    older = await service.save_draft(alice, _draft(summary="older"))
    newer = await service.save_draft(alice, _draft(summary="newer"))
    await service.save_draft(user(), _draft())

    listed = await service.list_drafts(alice)

    assert [(d.draft_id, d.draft.summary) for d in listed] == [
        (newer, "newer"),
        (older, "older"),
    ]


async def test_a_sent_draft_leaves_the_list(service, user) -> None:
    alice = user()
    draft_id = await service.save_draft(alice, _draft())

    await service.submit_draft(alice, draft_id, _draft(), via="human")

    assert await service.list_drafts(alice) == ()


async def test_discard_draft_removes_it(service, user) -> None:
    alice = user()
    draft_id = await service.save_draft(alice, _draft())

    await service.discard_draft(alice, draft_id)

    assert await service.list_drafts(alice) == ()
    with pytest.raises(FeedbackDraftNotFoundError):
        await service.get_draft(alice, draft_id)


async def test_discarding_another_users_draft_is_not_found_and_keeps_it(
    service, user
) -> None:
    alice = user()
    draft = _draft()
    draft_id = await service.save_draft(alice, draft)

    with pytest.raises(FeedbackDraftNotFoundError):
        await service.discard_draft(user(), draft_id)

    assert await service.get_draft(alice, draft_id) == draft


async def test_discarding_an_unknown_or_expired_draft_is_not_found(
    service, user, postgres_dsn
) -> None:
    alice = user()
    draft_id = await service.save_draft(alice, _draft())
    await _expire_draft(postgres_dsn, draft_id)

    with pytest.raises(FeedbackDraftNotFoundError):
        await service.discard_draft(alice, draft_id)
    with pytest.raises(FeedbackDraftNotFoundError):
        await service.discard_draft(alice, "no-such-draft")


async def test_discarding_a_draft_logs_who_without_its_text(service, user) -> None:
    alice = user()
    draft_id = await service.save_draft(alice, _draft(summary="secret-ish summary"))

    with structlog.testing.capture_logs() as logs:
        await service.discard_draft(alice, draft_id)

    assert logs == [
        {
            "event": "feedback.draft_discarded",
            "log_level": "info",
            "subject": alice.subject,
            "draft_id": draft_id,
        }
    ]


@pytest.mark.parametrize("method", ["list_drafts", "discard_draft"])
async def test_draft_list_and_discard_require_report_feedback(
    store, user, method
) -> None:
    service = FeedbackService(
        store,
        EntitlementPolicy(group_permissions={"triage": ["manage_feedback"]}),
        InMemorySharedState(),
        broker_version="9.9.9",
        service_names=frozenset(),
        submit_interval_seconds=0,
        usage_store=InMemoryUsageStore(),
    )
    args = (user(),) if method == "list_drafts" else (user(), "some-draft")

    with pytest.raises(FeedbackForbiddenError):
        await getattr(service, method)(*args)


# ---------------------------------------------------------------------------
# Audit records (#643)
# ---------------------------------------------------------------------------


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch) -> list[AuditRecord]:
    records: list[AuditRecord] = []

    async def _capture(record: AuditRecord) -> None:
        records.append(record)

    monkeypatch.setattr(service_module, "write_audit", _capture)
    return records


async def test_a_submission_is_audited_with_the_category_and_via(
    service, user, audited
) -> None:
    alice = user()

    report = await service.submit(alice, _draft(), via="agent")

    [record] = audited
    assert record.action == "feedback.submitted"
    assert record.action_type == "state_change"
    assert record.subject == alice.subject
    assert record.permission == "report_feedback"
    assert record.args_summary == (
        f"report_id={report.report_id} category=broken_tool "
        "service=servicex_service via=agent"
    )
    assert record.audit_id
    assert record.request_id


async def test_a_replayed_idempotency_key_writes_no_second_audit_record(
    service, user, audited
) -> None:
    alice = user()
    draft = _draft(idempotency_key="retry-key")

    await service.submit(alice, draft, via="human")
    await service.submit(alice, draft, via="human")

    assert [r.action for r in audited] == ["feedback.submitted"]


async def test_a_refused_submission_writes_no_audit_record(
    limited, user, audited
) -> None:
    alice = user()
    await limited.submit(alice, _draft(), via="human")
    audited.clear()

    with pytest.raises(FeedbackRateLimitedError):
        await limited.submit(alice, _draft(), via="human")

    assert audited == []


async def test_a_sent_draft_is_audited_with_the_via_the_report_records(
    service, user, audited
) -> None:
    alice = user()
    draft_id = await service.save_draft(alice, _draft())

    report = await service.submit_draft(alice, draft_id, _draft(), via="human")

    [record] = audited
    assert record.action == "feedback.submitted"
    assert record.args_summary.endswith("via=human")
    assert report.via == "human"


async def test_a_followup_is_audited_by_report_id_and_via(
    service, user, audited
) -> None:
    alice = user()
    report = await service.submit(alice, _draft(), via="human")
    audited.clear()

    await service.add_own_followup(alice, report.report_id, "More.", via="agent")

    [record] = audited
    assert record.action == "feedback.followup_added"
    assert record.subject == alice.subject
    assert record.args_summary == f"report_id={report.report_id} via=agent"


async def test_a_triage_update_audits_changed_field_names_and_enum_values_only(
    service, user, audited
) -> None:
    alice, manager = user(), user(groups=["triage"])
    report = await service.submit(alice, _draft(), via="human")
    audited.clear()

    await service.triage_update(
        manager,
        report.report_id,
        TriageUpdate(
            status="acknowledged",
            service="gateway_service",
            classification="duplicate",
            add_external_link="https://example.org/issues/7",
            internal_note="PRIVATE-NOTE",
            followup="PRIVATE-REPLY",
        ),
        via="human",
    )

    [record] = audited
    assert record.action == "feedback.triage_updated"
    assert record.permission == "manage_feedback"
    assert record.subject == manager.subject
    assert record.args_summary == (
        f"report_id={report.report_id} "
        "changed=status,classification,service,link,note,reply "
        "status=acknowledged service=gateway_service via=human"
    )


async def test_no_free_text_reaches_an_audit_record(service, user, audited) -> None:
    alice, manager = user(), user(groups=["triage"])
    draft = _draft(summary="SECRET-SUMMARY", details="SECRET-DETAILS")
    report = await service.submit(alice, draft, via="agent")
    await service.add_own_followup(
        alice, report.report_id, "SECRET-FOLLOWUP", via="agent"
    )
    await service.triage_update(
        manager,
        report.report_id,
        TriageUpdate(
            classification="SECRET-CLASS",
            add_external_link="https://example.org/SECRET-LINK",
            internal_note="SECRET-NOTE",
            followup="SECRET-REPLY",
        ),
        via="agent",
    )

    assert len(audited) == 3
    assert "SECRET" not in json.dumps([vars(r) for r in audited])


async def test_a_failed_triage_update_writes_no_audit_record(
    service, user, audited
) -> None:
    manager = user(groups=["triage"])

    with pytest.raises(FeedbackNotFoundError):
        await service.triage_update(
            manager, str(uuid.uuid4()), TriageUpdate(status="closed"), via="human"
        )

    assert audited == []


async def test_reads_write_no_audit_record(service, user, audited) -> None:
    alice, manager = user(), user(groups=["triage"])
    report = await service.submit(alice, _draft(), via="human")
    audited.clear()

    await service.get_own(alice, report.report_id)
    await service.list_own(alice)
    await service.triage_get(manager, report.report_id)
    await service.triage_list(manager)

    assert audited == []
