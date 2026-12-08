"""The feedback inbox's /v1 routes (issue #587) on the booted app, against a real ephemeral Postgres.

The shipped development policy grants report_feedback to every
authenticated user and manage_feedback to af-admins. The database is shared
across the session, so every test acts as fresh, random subjects.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest
from broker_state_helpers import set_broker_state

from af_mcp_broker.audit import AuditRecord
from af_mcp_broker.feedback import FeedbackDraft
from af_mcp_broker.feedback import service as feedback_service
from af_mcp_broker.feedback.drafts import DRAFT_TTL_SECONDS
from af_mcp_broker.principal_directory import (
    PrincipalNotFoundError,
    UserProfile,
    UserProfileDirectory,
)
from af_mcp_broker.user_search import UserSearch

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from fastapi.testclient import TestClient


_REPORT = {
    "category": "broken_tool",
    "summary": "servicex_get_structure returns a 500",
    "details": "Called with a complete PHYSLITE dataset; it fails after 30 s.",
    "audit_ids": [str(uuid.uuid4())],
}


@pytest.fixture
def submit_interval_seconds() -> int:
    """The chart's default submission limit; a test parametrizes it to 0 to file several reports as one user."""
    return 600


@pytest.fixture
def api(
    app_client_factory,
    make_principal,
    monkeypatch,
    postgres_dsn,
    submit_interval_seconds,
) -> Iterator[tuple[TestClient, Callable[..., Any]]]:
    """Yield ``(client, act_as)``; ``act_as(groups)`` makes later requests come from *subject* (default: a fresh one) in *groups* and returns that principal."""
    monkeypatch.setenv("FEEDBACK_ENABLED", "true")
    monkeypatch.setenv("POSTGRES_DSN", postgres_dsn)
    monkeypatch.setenv("FEEDBACK_SUBMIT_INTERVAL_SECONDS", str(submit_interval_seconds))
    with app_client_factory() as (client, state):

        def act_as(
            groups: list[str] | None = None,
            *,
            subject: str | None = None,
            **kwargs: Any,
        ) -> Any:
            state["principal"] = make_principal(
                subject=subject or f"sub-{uuid.uuid4()}",
                groups=["atlas"] if groups is None else groups,
                **kwargs,
            )
            return state["principal"]

        act_as()
        yield client, act_as


def _submit(client: TestClient, **overrides: Any) -> dict[str, Any]:
    resp = client.post("/v1/feedback", json={**_REPORT, **overrides})
    assert resp.status_code == 201, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# The reporter's routes
# ---------------------------------------------------------------------------


def test_a_report_is_submitted_listed_and_read(api) -> None:
    client, _act_as = api

    submitted = _submit(client)
    listed = client.get("/v1/feedback").json()
    read = client.get(f"/v1/feedback/{submitted['report_id']}").json()

    assert submitted["status"] == "submitted"
    assert submitted["summary"] == _REPORT["summary"]
    assert [r["report_id"] for r in listed["reports"]] == [submitted["report_id"]]
    assert read == submitted


def test_the_reporter_view_hides_triage_fields(api) -> None:
    client, _act_as = api

    report = _submit(client)

    assert "classification" not in report
    assert "history" not in report
    assert "reporter_subject" not in report


def test_a_repeated_idempotency_key_returns_the_first_report(api) -> None:
    client, _act_as = api

    first = _submit(client, idempotency_key="portal-form-1")
    second = _submit(client, idempotency_key="portal-form-1")

    assert second["report_id"] == first["report_id"]
    assert len(client.get("/v1/feedback").json()["reports"]) == 1


def test_a_second_report_within_ten_minutes_is_429(api) -> None:
    client, _act_as = api
    _submit(client)

    resp = client.post("/v1/feedback", json={**_REPORT, "summary": "another"})

    assert resp.status_code == 429
    body = resp.json()
    assert body["detail"].startswith(
        "Only one feedback report can be sent every 10 minutes;"
    )
    assert 0 < body["retry_after_seconds"] <= 600
    assert resp.headers["Retry-After"] == str(body["retry_after_seconds"])


def test_a_followup_is_added_to_ones_own_report(api) -> None:
    client, _act_as = api
    report_id = _submit(client)["report_id"]

    resp = client.post(
        f"/v1/feedback/{report_id}/followups", json={"body": "It also fails for MC."}
    )

    assert resp.status_code == 201, resp.text
    assert [f["body"] for f in resp.json()["followups"]] == ["It also fails for MC."]


def test_another_users_report_looks_missing(api) -> None:
    client, act_as = api
    report_id = _submit(client)["report_id"]
    act_as()

    read = client.get(f"/v1/feedback/{report_id}")
    followup = client.post(f"/v1/feedback/{report_id}/followups", json={"body": "x"})

    for resp in (read, followup):
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Feedback report not found."


def test_an_invalid_report_is_422_with_the_services_reason(api) -> None:
    client, _act_as = api

    resp = client.post("/v1/feedback", json={**_REPORT, "category": "feature_request"})

    assert resp.status_code == 422
    assert "Unknown category" in resp.json()["detail"]


def test_a_pat_narrowed_without_report_feedback_cannot_report(api) -> None:
    """require_permission reads the same narrowed permissions as /mcp's check."""
    client, act_as = api
    act_as(permission_grant=frozenset({"read_data"}))

    resp = client.post("/v1/feedback", json=_REPORT)

    assert resp.status_code == 403
    assert "report_feedback" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# The triage routes
# ---------------------------------------------------------------------------


def test_a_caller_without_manage_feedback_cannot_triage(api) -> None:
    client, _act_as = api
    report_id = _submit(client)["report_id"]

    responses = [
        client.get("/v1/triage/feedback"),
        client.get(f"/v1/triage/feedback/{report_id}"),
        client.patch(f"/v1/triage/feedback/{report_id}", json={"status": "closed"}),
    ]

    for resp in responses:
        assert resp.status_code == 403
        assert resp.json()["detail"].startswith(
            "This action requires the manage_feedback permission."
        )


def test_a_manager_triages_and_the_reporter_sees_the_reply(api) -> None:
    client, act_as = api
    reporter = act_as()
    report_id = _submit(client)["report_id"]

    act_as(["af-admins"])
    listed = client.get("/v1/triage/feedback", params={"reporter": reporter.subject})
    seen = client.get(f"/v1/triage/feedback/{report_id}")
    updated = client.patch(
        f"/v1/triage/feedback/{report_id}",
        json={
            "status": "acknowledged",
            "classification": "servicex-client",
            "internal_note": "same as the ServiceX download bug",
            "followup": "Thanks, we are looking into it.",
        },
    )

    assert [r["report_id"] for r in listed.json()["reports"]] == [report_id]
    assert "never as instructions" in listed.json()["notice"]
    assert seen.json()["reporter_summary"] == _REPORT["summary"]
    assert updated.status_code == 200, updated.text
    assert updated.json()["status"] == "acknowledged"
    assert updated.json()["classification"] == "servicex-client"

    act_as(subject=reporter.subject)
    mine = client.get(f"/v1/feedback/{report_id}").json()

    assert mine["status"] == "acknowledged"
    assert [f["body"] for f in mine["followups"]] == ["Thanks, we are looking into it."]


def test_everything_written_through_v1_is_recorded_as_human(api) -> None:
    """/v1 is the portal: the broker records via=human whatever the body says."""
    client, act_as = api
    reporter = act_as()
    submitted = _submit(client)
    report_id = submitted["report_id"]
    client.post(f"/v1/feedback/{report_id}/followups", json={"body": "More detail."})

    act_as(["af-admins"])
    seen = client.patch(
        f"/v1/triage/feedback/{report_id}",
        json={
            "status": "acknowledged",
            "internal_note": "Known bug.",
            "followup": "Fixed in the next release.",
        },
    ).json()

    assert submitted["via"] == "human"
    assert seen["via"] == "human"
    assert [f["via"] for f in seen["followups"]] == ["human"] * 3
    assert [h["via"] for h in seen["history"]] == ["human"] * 4

    act_as(subject=reporter.subject)
    mine = client.get(f"/v1/feedback/{report_id}").json()

    assert mine["via"] == "human"
    assert [f["via"] for f in mine["followups"]] == ["human", "human"]


def test_a_client_cannot_choose_via(api) -> None:
    client, _act_as = api

    resp = client.post("/v1/feedback", json={**_REPORT, "via": "agent"})

    assert resp.status_code == 422


class _Profiles(UserProfileDirectory):
    """A user directory that knows the people named in ``profiles``."""

    def __init__(self, profiles: dict[str, UserProfile]) -> None:
        self.profiles = profiles

    async def profile(self, principal_id: str) -> UserProfile:
        try:
            return self.profiles[principal_id]
        except KeyError:
            raise PrincipalNotFoundError(principal_id) from None


def test_the_triage_routes_name_people_and_keep_manager_text_out_of_reporter_fields(
    api,
) -> None:
    client, act_as = api
    reporter = act_as()
    report_id = _submit(client)["report_id"]
    client.post(f"/v1/feedback/{report_id}/followups", json={"body": "More detail."})
    manager = act_as(["af-admins"])
    set_broker_state(
        client.app,
        user_search=UserSearch(
            _Profiles({manager.subject: UserProfile("grace", None, "", "Grace Hopper")})
        ),
    )

    updated = client.patch(
        f"/v1/triage/feedback/{report_id}",
        json={"internal_note": "Known bug.", "followup": "Fixed in the next release."},
    ).json()
    listed = client.get("/v1/triage/feedback", params={"reporter": reporter.subject})
    seen = client.get(f"/v1/triage/feedback/{report_id}").json()

    assert updated == seen
    # The directory does not know the reporter: the subject stands in.
    assert listed.json()["reports"][0]["reporter_name"] == reporter.subject
    assert seen["reporter_name"] == reporter.subject
    assert [
        (f["author_name"], f["reporter_body"], f["body"], f["internal"])
        for f in seen["followups"]
    ] == [
        (reporter.subject, "More detail.", None, False),
        ("Grace Hopper", None, "Known bug.", True),
        ("Grace Hopper", None, "Fixed in the next release.", False),
    ]
    assert {h["actor_name"] for h in seen["history"]} == {
        reporter.subject,
        "Grace Hopper",
    }

    act_as(subject=reporter.subject)
    mine = client.get(f"/v1/feedback/{report_id}").json()

    assert "reporter_name" not in mine
    assert all(
        set(f) == {"author_role", "body", "created_at", "via"}
        for f in mine["followups"]
    )


@pytest.mark.parametrize("submit_interval_seconds", [0])
def test_the_lists_page_by_state_and_count_active_and_finished(api) -> None:
    client, act_as = api
    reporter = act_as()
    kept = _submit(client)["report_id"]
    done = _submit(client, summary="second")["report_id"]
    act_as(["af-admins"])
    client.patch(f"/v1/triage/feedback/{done}", json={"status": "resolved"})

    triage = client.get(
        "/v1/triage/feedback",
        params={"reporter": reporter.subject, "state": "active", "limit": 1},
    ).json()
    act_as(subject=reporter.subject)
    mine = client.get("/v1/feedback", params={"state": "finished"}).json()

    assert [r["report_id"] for r in triage["reports"]] == [kept]
    assert (triage["active_count"], triage["finished_count"]) == (1, 1)
    assert triage["has_more"] is False
    assert [r["report_id"] for r in mine["reports"]] == [done]
    assert (mine["active_count"], mine["finished_count"], mine["has_more"]) == (
        1,
        1,
        False,
    )


def test_an_unknown_state_is_422(api) -> None:
    client, _act_as = api

    resp = client.get("/v1/feedback", params={"state": "all"})

    assert resp.status_code == 422
    assert "Unknown state 'all'" in resp.json()["detail"]


def test_a_triage_change_to_a_report_changed_since_it_was_read_is_409(api) -> None:
    client, act_as = api
    reporter = act_as()
    report_id = _submit(client)["report_id"]
    act_as(["af-admins"])
    seen = client.get(f"/v1/triage/feedback/{report_id}").json()
    act_as(subject=reporter.subject)
    client.post(f"/v1/feedback/{report_id}/followups", json={"body": "More detail."})
    act_as(["af-admins"])

    stale = client.patch(
        f"/v1/triage/feedback/{report_id}",
        json={"status": "acknowledged", "expected_updated_at": seen["updated_at"]},
    )

    assert stale.status_code == 409
    assert stale.json()["detail"] == (
        "This report changed since you loaded it. Reload it and make your change again."
    )


def test_a_manager_corrects_a_reports_service(api) -> None:
    client, act_as = api
    act_as()
    report_id = _submit(client, service="rucio")["report_id"]
    act_as(["af-admins"])

    updated = client.patch(f"/v1/triage/feedback/{report_id}", json={"service": "docs"})
    unknown = client.patch(
        f"/v1/triage/feedback/{report_id}", json={"service": "af-credmon"}
    )

    assert updated.status_code == 200, updated.text
    assert updated.json()["service"] == "docs"
    assert [
        (h["field"], h["old_value"], h["new_value"]) for h in updated.json()["history"]
    ] == [("service", "rucio", "docs")]
    assert unknown.status_code == 422
    assert unknown.json()["detail"] == (
        "Unknown service 'af-credmon'; use a service name from "
        "af_list_mcp_servers, or an empty string for no particular service."
    )


def test_triage_of_a_missing_report_is_404(api) -> None:
    client, act_as = api
    act_as(["af-admins"])

    resp = client.patch(
        f"/v1/triage/feedback/{uuid.uuid4()}", json={"status": "closed"}
    )

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Disabled
# ---------------------------------------------------------------------------
# Drafts an agent saved for the user to send from the portal
# ---------------------------------------------------------------------------


def _save_draft(client: TestClient, principal: Any, **overrides: Any) -> str:
    """Save a draft as the MCP tool does, on the app's own event loop."""
    fields: dict[str, Any] = {
        "category": _REPORT["category"],
        "summary": _REPORT["summary"],
        "details": _REPORT["details"],
        "service": None,
        "audit_ids": tuple(_REPORT["audit_ids"]),
        "client_name": "claude-code",
        "idempotency_key": None,
    }
    fields.update(overrides)
    feedback = client.app.state.broker.feedback  # type: ignore[attr-defined]
    return client.portal.call(feedback.save_draft, principal, FeedbackDraft(**fields))  # type: ignore[union-attr]


def test_the_owner_reads_a_saved_draft(api) -> None:
    client, act_as = api
    draft_id = _save_draft(client, act_as())

    resp = client.get(f"/v1/feedback/drafts/{draft_id}")

    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "draft_id": draft_id,
        "category": _REPORT["category"],
        "summary": _REPORT["summary"],
        "details": _REPORT["details"],
        "service": None,
        "audit_ids": _REPORT["audit_ids"],
        "client_name": "claude-code",
    }


def test_another_users_draft_is_404(api) -> None:
    client, act_as = api
    draft_id = _save_draft(client, act_as())
    act_as()

    resp = client.get(f"/v1/feedback/drafts/{draft_id}")

    assert resp.status_code == 404
    assert resp.json()["detail"] == (
        "Feedback draft not found. Drafts last seven days, and a sent or "
        "discarded draft is gone."
    )


def test_submitting_with_a_draft_id_records_the_agents_client(api) -> None:
    client, act_as = api
    draft_id = _save_draft(client, act_as())

    report = _submit(client, summary="Edited in the portal", draft_id=draft_id)

    assert report["summary"] == "Edited in the portal"
    assert client.get(f"/v1/feedback/drafts/{draft_id}").status_code == 404
    act_as(["af-admins"])
    seen = client.get(f"/v1/triage/feedback/{report['report_id']}").json()
    assert seen["context"]["client_name"] == "claude-code"


def test_submitting_another_users_draft_is_404(api) -> None:
    client, act_as = api
    draft_id = _save_draft(client, act_as())
    act_as()

    resp = client.post("/v1/feedback", json={**_REPORT, "draft_id": draft_id})

    assert resp.status_code == 404


def _expire_draft(client: TestClient, postgres_dsn: str, draft_id: str) -> None:
    """Move *draft_id*'s expiry into the past, on the app's own event loop."""

    async def _expire() -> None:
        conn = await asyncpg.connect(postgres_dsn)
        try:
            await conn.execute(
                "UPDATE af_mcp_feedback_drafts SET expires_at = $2 WHERE draft_id = $1",
                draft_id,
                time.time() - 1,
            )
        finally:
            await conn.close()

    client.portal.call(_expire)  # type: ignore[union-attr]


def test_the_owner_lists_their_drafts_newest_first(api) -> None:
    client, act_as = api
    alice = act_as()
    older = _save_draft(client, alice, summary="older")
    newer = _save_draft(client, alice, summary="newer", service="docs")
    _save_draft(client, act_as())
    act_as(subject=alice.subject)

    resp = client.get("/v1/feedback/drafts")

    assert resp.status_code == 200, resp.text
    drafts = resp.json()["drafts"]
    assert [d["draft_id"] for d in drafts] == [newer, older]
    first = drafts[0]
    assert set(first) == {
        "draft_id",
        "summary",
        "category",
        "service",
        "created_at",
        "expires_at",
    }
    assert (first["summary"], first["category"], first["service"]) == (
        "newer",
        _REPORT["category"],
        "docs",
    )
    assert first["expires_at"] == pytest.approx(first["created_at"] + DRAFT_TTL_SECONDS)


def test_the_draft_list_is_empty_without_drafts(api) -> None:
    client, _act_as = api

    resp = client.get("/v1/feedback/drafts")

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"drafts": []}


def test_an_expired_draft_is_not_listed_read_or_discarded(api, postgres_dsn) -> None:
    client, act_as = api
    draft_id = _save_draft(client, act_as())
    _expire_draft(client, postgres_dsn, draft_id)

    assert client.get("/v1/feedback/drafts").json() == {"drafts": []}
    assert client.get(f"/v1/feedback/drafts/{draft_id}").status_code == 404
    assert client.delete(f"/v1/feedback/drafts/{draft_id}").status_code == 404


def test_the_owner_discards_a_draft(api) -> None:
    client, act_as = api
    draft_id = _save_draft(client, act_as())

    resp = client.delete(f"/v1/feedback/drafts/{draft_id}")

    assert resp.status_code == 204
    assert resp.content == b""
    assert client.get(f"/v1/feedback/drafts/{draft_id}").status_code == 404
    assert client.get("/v1/feedback/drafts").json() == {"drafts": []}


def test_discarding_another_users_or_an_unknown_draft_is_the_same_404(api) -> None:
    client, act_as = api
    alice = act_as()
    draft_id = _save_draft(client, alice)
    act_as()

    others = client.delete(f"/v1/feedback/drafts/{draft_id}")
    unknown = client.delete("/v1/feedback/drafts/no-such-draft")

    assert others.status_code == unknown.status_code == 404
    assert others.json() == unknown.json()
    act_as(subject=alice.subject)
    assert client.get(f"/v1/feedback/drafts/{draft_id}").status_code == 200


def test_a_sent_draft_leaves_the_list(api) -> None:
    client, act_as = api
    draft_id = _save_draft(client, act_as())

    _submit(client, draft_id=draft_id)

    assert client.get("/v1/feedback/drafts").json() == {"drafts": []}


def test_a_caller_without_report_feedback_cannot_list_or_discard_drafts(api) -> None:
    client, act_as = api
    act_as(permission_grant=frozenset({"read_data"}))

    responses = [
        client.get("/v1/feedback/drafts"),
        client.delete("/v1/feedback/drafts/some-draft"),
    ]

    for resp in responses:
        assert resp.status_code == 403
        assert "report_feedback" in resp.json()["detail"]


# ---------------------------------------------------------------------------


def test_every_route_is_404_when_the_inbox_is_off(app_client) -> None:
    client, _state = app_client
    report_id = str(uuid.uuid4())

    responses = [
        client.get("/v1/feedback"),
        client.post("/v1/feedback", json=_REPORT),
        client.get(f"/v1/feedback/{report_id}"),
        client.post(f"/v1/feedback/{report_id}/followups", json={"body": "x"}),
        client.get("/v1/feedback/drafts"),
        client.get("/v1/feedback/drafts/some-draft"),
        client.delete("/v1/feedback/drafts/some-draft"),
        client.get("/v1/triage/feedback"),
        client.get(f"/v1/triage/feedback/{report_id}"),
        client.patch(f"/v1/triage/feedback/{report_id}", json={"status": "closed"}),
    ]

    for resp in responses:
        assert resp.status_code == 404
        assert resp.json()["detail"] == (
            "The feedback inbox is not enabled on this deployment."
        )


# ---------------------------------------------------------------------------
# The cited calls (#674)
# ---------------------------------------------------------------------------


def test_a_report_carries_what_the_broker_recorded_of_its_cited_calls(api) -> None:
    client, act_as = api
    reporter = act_as()
    call = AuditRecord(
        subject=reporter.subject,
        uid=None,
        permission="use_servicex",
        target="servicex_service",
        action="servicex_get_structure",
        action_type="read",
        args_summary="dataset=SECRET-ARGUMENT",
        timestamp=time.time(),
        request_id="req-674",
        mcp_service="servicex_service",
        outcome="error",
        duration_ms=1500.0,
    )
    asyncio.run(client.app.state.broker.usage_store.record(call))
    unknown = str(uuid.uuid4())

    report_id = _submit(client, audit_ids=[call.audit_id, unknown])["report_id"]
    act_as(["af-admins"])
    triage = client.get(f"/v1/triage/feedback/{report_id}").json()

    assert triage["audit_ids"] == [call.audit_id, unknown]
    assert triage["context"]["calls"] == [
        {
            "audit_id": call.audit_id,
            "tool": "servicex_get_structure",
            "service": "servicex_service",
            "outcome": "error",
            "duration_ms": 1500.0,
            "request_id": "req-674",
        },
        {"audit_id": unknown},
    ]
    assert "SECRET" not in str(triage)


# ---------------------------------------------------------------------------
# Audit records (#643)
# ---------------------------------------------------------------------------


@pytest.fixture
def feedback_audits(monkeypatch) -> list[AuditRecord]:
    """Capture every audit record the feedback service writes."""
    records: list[AuditRecord] = []

    async def _capture(record: AuditRecord) -> None:
        records.append(record)

    monkeypatch.setattr(feedback_service, "write_audit", _capture)
    return records


def test_every_v1_feedback_change_is_audited_as_human(api, feedback_audits) -> None:
    client, act_as = api
    reporter = act_as()
    report_id = _submit(client)["report_id"]
    client.post(f"/v1/feedback/{report_id}/followups", json={"body": "More detail."})
    manager = act_as(["af-admins"])
    client.patch(
        f"/v1/triage/feedback/{report_id}",
        json={"status": "acknowledged", "internal_note": "Known bug."},
    )
    client.get(f"/v1/feedback/{report_id}")
    client.get("/v1/triage/feedback")

    assert [(r.action, r.subject) for r in feedback_audits] == [
        ("feedback.submitted", reporter.subject),
        ("feedback.followup_added", reporter.subject),
        ("feedback.triage_updated", manager.subject),
    ]
    assert [r.args_summary for r in feedback_audits] == [
        f"report_id={report_id} category=broken_tool via=human",
        f"report_id={report_id} via=human",
        f"report_id={report_id} changed=status,note status=acknowledged via=human",
    ]
    assert all(r.request_id and r.audit_id for r in feedback_audits)
    assert "Known bug" not in repr(feedback_audits)
