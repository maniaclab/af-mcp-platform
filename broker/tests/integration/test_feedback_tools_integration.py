"""The feedback inbox's MCP tools (#587) end to end: a real build_aggregator() stack, real signed JWTs, real fastmcp clients of both protocol eras, and a real ephemeral Postgres.

The database is shared across the session, so every test signs in as fresh,
random subjects.
"""

from __future__ import annotations

import base64
import json
import re
import time
import uuid
from typing import TYPE_CHECKING, Any

import pytest
from broker_state_helpers import aggregator_inputs
from conftest import AUDIENCE, ISSUER, make_claims, run_aggregator_async
from cryptography.fernet import Fernet
from fastmcp.client.elicitation import ElicitResult
from fastmcp.exceptions import ToolError
from pydantic import SecretStr

from af_mcp_broker import metering as pipeline
from af_mcp_broker.audit import AuditRecord
from af_mcp_broker.authorization import EntitlementPolicy
from af_mcp_broker.config import Settings
from af_mcp_broker.credentials import CredentialRegistry
from af_mcp_broker.feedback import FeedbackService
from af_mcp_broker.feedback import service as feedback_service
from af_mcp_broker.feedback.store import PostgresFeedbackStore
from af_mcp_broker.mcp.aggregator import build_aggregator
from af_mcp_broker.mcp.middleware import authorization_mw
from af_mcp_broker.pat import mint_pat
from af_mcp_broker.principal_directory import (
    PrincipalNotFoundError,
    UserProfile,
    UserProfileDirectory,
)
from af_mcp_broker.service_registry import (
    REPORT_FEEDBACK_TOOL_NAME,
    TRIAGE_FEEDBACK_TOOL_NAMES,
    ServiceRegistry,
)
from af_mcp_broker.shared_state import InMemorySharedState
from af_mcp_broker.token_registry import InMemoryTokenRegistryBackend, TokenRecord
from af_mcp_broker.usage import InMemoryUsageStore
from af_mcp_broker.user_search import UserSearch

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import asyncpg
    from fastmcp import Client
    from fastmcp.utilities.tests import ASGIServer


_AUDIT_SUFFIX = re.compile(r" \(audit_id: [0-9a-f-]{36}\)$")


def _policy() -> EntitlementPolicy:
    """Reporters may report; triage may also manage every report."""
    return EntitlementPolicy(
        group_permissions={
            "reporters": ["report_feedback"],
            "triage": ["report_feedback", "manage_feedback"],
            "__authenticated__": [],
        }
    )


_USER_TOOLS = {
    "af_report_feedback",
    "af_get_feedback",
    "af_list_feedback",
    "af_add_feedback_followup",
}


@pytest.fixture
def settings(request: pytest.FixtureRequest) -> Settings:
    """Settings without a portal, unless a test parametrizes this fixture with a PORTAL_URL."""
    return Settings(
        oidc_issuer=ISSUER,
        oidc_audience=AUDIENCE,
        broker_state_key=SecretStr(Fernet.generate_key().decode()),
        portal_url=getattr(request, "param", ""),
    )


@pytest.fixture
def usage_store() -> InMemoryUsageStore:
    """The usage store the inbox resolves a report's cited audit_ids in."""
    return InMemoryUsageStore()


@pytest.fixture
async def feedback(
    postgres_pool: asyncpg.Pool, usage_store: InMemoryUsageStore
) -> FeedbackService:
    store = PostgresFeedbackStore(postgres_pool)
    await store.start()
    policy = _policy()
    return FeedbackService(
        store,
        policy,
        InMemorySharedState(),
        broker_version="9.9.9",
        service_names=frozenset({"gateway_service"}),
        submit_interval_seconds=600,
        usage_store=usage_store,
    )


class _Profiles(UserProfileDirectory):
    """A user directory that knows the people a test adds to ``profiles``."""

    def __init__(self) -> None:
        self.profiles: dict[str, UserProfile] = {}

    async def profile(self, principal_id: str) -> UserProfile:
        try:
            return self.profiles[principal_id]
        except KeyError:
            raise PrincipalNotFoundError(principal_id) from None


@pytest.fixture
def profiles() -> _Profiles:
    return _Profiles()


@pytest.fixture
def pat_backend() -> InMemoryTokenRegistryBackend:
    return InMemoryTokenRegistryBackend()


@pytest.fixture
async def server(
    settings,
    feedback,
    static_principal_cache,
    sig_key,
    prime_jwks,
    pat_backend,
    profiles,
) -> AsyncIterator[ASGIServer]:
    prime_jwks([sig_key.jwk])
    principal_cache, _directory = static_principal_cache
    policy = _policy()
    mcp = build_aggregator(
        ServiceRegistry(),
        settings,
        policy,
        CredentialRegistry(),
        **aggregator_inputs(),
        feedback=feedback,
        user_search=UserSearch(profiles),
    )
    async with run_aggregator_async(
        mcp,
        settings=settings,
        principal_cache=principal_cache,
        pat_backend=pat_backend,
    ) as served:
        yield served


@pytest.fixture
def sign_in(static_principal_cache, sig_key):  # type: ignore[no-untyped-def]
    """Return a bearer token for a fresh subject in *groups* (default: reporters)."""
    _cache, directory = static_principal_cache

    def _sign_in(groups: list[str] | None = None, *, subject: str = "") -> str:
        subject = subject or f"sub-{uuid.uuid4()}"
        directory.groups_by_subject[subject] = (
            ["reporters"] if groups is None else groups
        )
        return sig_key.sign(make_claims(sub=subject))

    return _sign_in


@pytest.fixture
def mint_pat_for(static_principal_cache, pat_backend):  # type: ignore[no-untyped-def]
    """Return a plaintext PAT, as an agent holds one, for a fresh subject in *groups*."""
    _cache, directory = static_principal_cache

    async def _mint(
        groups: list[str], permission_grant: frozenset[str] | None = None
    ) -> str:
        subject = f"sub-{uuid.uuid4()}"
        directory.groups_by_subject[subject] = groups
        plaintext, lookup_id, secret_hash = mint_pat()
        now = time.time()
        await pat_backend.add(
            TokenRecord(
                lookup_id=lookup_id,
                principal_id=subject,
                secret_hash=secret_hash,
                name="agent",
                created_at=now,
                expires_at=now + 3600,
                revoked_at=None,
                last_used_at=None,
                permission_grant=permission_grant,
            )
        )
        return plaintext

    return _mint


class _Answer:
    """An elicitation handler recording what the user was shown, then answering."""

    def __init__(self, *, confirm: bool, action: str = "accept") -> None:
        self.messages: list[str] = []
        self._confirm = confirm
        self._action = action

    async def __call__(self, message, response_type, params, context):  # type: ignore[no-untyped-def]
        self.messages.append(message)
        return ElicitResult(action=self._action, content={"confirm": self._confirm})


class _Choose:
    """An elicitation handler recording the prompt and form, then picking *value* from the choice."""

    def __init__(self, value: str | None, *, action: str = "accept") -> None:
        self.messages: list[str] = []
        self.schemas: list[dict[str, Any]] = []
        self._value = value
        self._action = action

    async def __call__(self, message, response_type, params, context):  # type: ignore[no-untyped-def]
        self.messages.append(message)
        self.schemas.append(params.requested_schema)
        if self._action != "accept":
            return ElicitResult(action=self._action)
        return ElicitResult(action="accept", content={"value": self._value})


@pytest.fixture
def audits(monkeypatch: pytest.MonkeyPatch) -> list[AuditRecord]:
    """Capture every audit record the authorization middleware writes."""
    captured: list[AuditRecord] = []

    async def _capture(record: AuditRecord) -> None:
        captured.append(record)

    monkeypatch.setattr(authorization_mw, "write_audit", _capture)
    # Success and error records reach the log through the metering backend
    # (aggregator_inputs' inline one), which writes via pipeline.write_audit.
    monkeypatch.setattr(pipeline, "write_audit", _capture)
    return captured


def _client(
    server: ASGIServer, token: str, *, mode: str = "2026-07-28", handler: Any = None
) -> Client:
    return server.client(
        headers={"Authorization": f"Bearer {token}"},
        mode=mode,
        elicitation_handler=handler,
    )


_REPORT = {
    "category": "broken_tool",
    "summary": "servicex_get_structure returns a 500",
    "details": "Called with a complete PHYSLITE dataset; it fails after 30 s.",
    "service": "gateway_service",
    "audit_ids": [str(uuid.uuid4())],
}


# ---------------------------------------------------------------------------
# Submission and confirmation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
async def test_a_confirmed_report_is_stored_and_listed(
    server, sign_in, mode: str
) -> None:
    answer = _Answer(confirm=True)

    async with _client(server, sign_in(), mode=mode, handler=answer) as client:
        submitted = await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        listed = await client.call_tool("af_list_feedback", {})

    assert submitted.structured_content["submitted"] is True
    report_id = submitted.structured_content["report_id"]
    assert [r["report_id"] for r in listed.structured_content["reports"]] == [report_id]
    # The user saw everything the report stores before it was sent.
    [prompt] = answer.messages
    for shown in (_REPORT["summary"], _REPORT["details"], _REPORT["audit_ids"][0]):
        assert shown in prompt
    assert "Broker version: 9.9.9" in prompt


@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
@pytest.mark.parametrize(
    "answer",
    [_Answer(confirm=False), _Answer(confirm=True, action="decline")],
    ids=["unchecked", "declined"],
)
async def test_an_unconfirmed_report_sends_nothing(
    server, sign_in, mode: str, answer: _Answer
) -> None:
    async with _client(server, sign_in(), mode=mode, handler=answer) as client:
        submitted = await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        listed = await client.call_tool("af_list_feedback", {})

    assert submitted.structured_content["submitted"] is False
    assert submitted.structured_content["detail"] == (
        "The user did not confirm; nothing was sent."
    )
    assert listed.structured_content["reports"] == []


class _Broken:
    """An elicitation handler whose round trip fails."""

    async def __call__(self, message, response_type, params, context):  # type: ignore[no-untyped-def]
        raise RuntimeError("the client lost its terminal")


@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
async def test_an_unanswered_report_without_a_portal_is_refused_without_blaming_the_user(
    server, sign_in, mode: str
) -> None:
    cancel = _Choose(None, action="cancel")

    async with _client(server, sign_in(), mode=mode, handler=cancel) as client:
        with pytest.raises(ToolError) as excinfo:
            await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        listed = await client.call_tool("af_list_feedback", {})

    error = str(excinfo.value)
    assert error.startswith("No one answered the confirmation")
    assert "nothing was sent" in error
    assert "declined" not in error
    assert "did not confirm" not in error
    assert listed.structured_content["reports"] == []
    assert len(cancel.messages) == 1


async def test_the_list_tool_filters_by_state_and_says_what_is_left(
    server, sign_in
) -> None:
    async with _client(server, sign_in(), handler=_Answer(confirm=True)) as client:
        await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        active = await client.call_tool("af_list_feedback", {"state": "active"})
        finished = await client.call_tool("af_list_feedback", {"state": "finished"})

    assert len(active.structured_content["reports"]) == 1
    assert finished.structured_content["reports"] == []
    for listed in (active, finished):
        content = listed.structured_content
        assert (content["active_count"], content["finished_count"]) == (1, 0)
        assert content["has_more"] is False


async def test_a_client_that_cannot_confirm_is_refused(server, sign_in) -> None:
    async with _client(server, sign_in(), mode="legacy", handler=None) as client:
        with pytest.raises(ToolError) as excinfo:
            await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        listed = await client.call_tool("af_list_feedback", {})

    assert str(excinfo.value).startswith(
        "This client cannot show the confirmation the gateway requires"
    )
    assert _AUDIT_SUFFIX.search(str(excinfo.value))
    assert listed.structured_content["reports"] == []


@pytest.mark.parametrize("settings", ["https://portal.example.org/"], indirect=True)
async def test_a_client_that_cannot_confirm_gets_a_draft_to_send_from_the_portal(
    server, sign_in
) -> None:
    async with _client(server, sign_in(), mode="legacy", handler=None) as client:
        result = await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        listed = await client.call_tool("af_list_feedback", {})

    saved = result.structured_content
    assert saved["submitted"] is False
    assert saved["report_id"] is None
    assert saved["review_url"].startswith("https://portal.example.org/feedback/?draft=")
    assert saved["review_url"] in saved["detail"]
    assert "nothing was sent" in saved["detail"]
    assert "The link works for seven days" in saved["detail"]
    assert listed.structured_content["reports"] == []


# ---------------------------------------------------------------------------
# The confirmation's choice: send now, or review in the portal first
# ---------------------------------------------------------------------------

_PORTAL = "https://portal.example.org/"
_SEND_NOW = "Send now"
_REVIEW = "Review in the portal first"


def _subject_of(token: str) -> str:
    """Read the subject a test signed into *token*; the broker verified it, the test only reads it back."""
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))[
        "sub"
    ]


@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
@pytest.mark.parametrize("settings", [_PORTAL], indirect=True)
async def test_send_now_stores_the_report(server, sign_in, mode: str) -> None:
    choose = _Choose(_SEND_NOW)

    async with _client(server, sign_in(), mode=mode, handler=choose) as client:
        submitted = await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        listed = await client.call_tool("af_list_feedback", {})

    content = submitted.structured_content
    assert content["submitted"] is True
    assert content["review_url"] is None
    assert [r["report_id"] for r in listed.structured_content["reports"]] == [
        content["report_id"]
    ]
    [schema] = choose.schemas
    [prop] = schema["properties"].values()
    assert prop["enum"] == [_SEND_NOW, _REVIEW]


@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
@pytest.mark.parametrize("settings", [_PORTAL], indirect=True)
async def test_review_in_the_portal_saves_a_draft_and_sends_nothing(
    server, sign_in, feedback, make_principal, mode: str
) -> None:
    token = sign_in()

    async with _client(server, token, mode=mode, handler=_Choose(_REVIEW)) as client:
        result = await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        listed = await client.call_tool("af_list_feedback", {})

    saved = result.structured_content
    assert saved["submitted"] is False
    assert saved["report_id"] is None
    assert saved["review_url"].startswith(f"{_PORTAL}feedback/?draft=")
    assert saved["review_url"] in saved["detail"]
    assert "nothing was sent" in saved["detail"]
    assert "cannot ask" not in saved["detail"]
    assert listed.structured_content["reports"] == []
    draft_id = saved["review_url"].rsplit("=", 1)[1]
    owner = make_principal(subject=_subject_of(token), groups=["reporters"])
    draft = await feedback.get_draft(owner, draft_id)
    assert (draft.summary, draft.details) == (_REPORT["summary"], _REPORT["details"])
    # The portal's draft list shows it, so a lost review link is not a lost draft.
    assert [d.draft_id for d in await feedback.list_drafts(owner)] == [draft_id]


@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
@pytest.mark.parametrize("settings", [_PORTAL], indirect=True)
async def test_declining_the_choice_sends_nothing_and_saves_no_draft(
    server, sign_in, mode: str
) -> None:
    choose = _Choose(None, action="decline")

    async with _client(server, sign_in(), mode=mode, handler=choose) as client:
        result = await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        listed = await client.call_tool("af_list_feedback", {})

    assert result.structured_content["submitted"] is False
    assert result.structured_content["review_url"] is None
    assert result.structured_content["detail"] == (
        "The user did not confirm; nothing was sent."
    )
    assert listed.structured_content["reports"] == []
    assert len(choose.messages) == 1


@pytest.mark.parametrize(
    ("mode", "handler"),
    [
        ("2026-07-28", _Choose(None, action="cancel")),
        ("legacy", _Choose(None, action="cancel")),
        ("legacy", _Broken()),
    ],
    ids=["cancelled", "cancelled-legacy", "failed-legacy"],
)
@pytest.mark.parametrize("settings", [_PORTAL], indirect=True)
async def test_an_unanswered_choice_saves_a_draft_for_review(
    server, sign_in, feedback, make_principal, mode: str, handler: Any
) -> None:
    token = sign_in()

    async with _client(server, token, mode=mode, handler=handler) as client:
        result = await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        listed = await client.call_tool("af_list_feedback", {})

    saved = result.structured_content
    assert saved["submitted"] is False
    assert saved["report_id"] is None
    assert saved["review_url"].startswith(f"{_PORTAL}feedback/?draft=")
    assert saved["detail"].startswith("No one answered the confirmation")
    assert saved["review_url"] in saved["detail"]
    assert "declined" not in saved["detail"]
    assert listed.structured_content["reports"] == []
    draft_id = saved["review_url"].rsplit("=", 1)[1]
    draft = await feedback.get_draft(
        make_principal(subject=_subject_of(token), groups=["reporters"]), draft_id
    )
    assert draft.summary == _REPORT["summary"]


@pytest.mark.parametrize("settings", [_PORTAL], indirect=True)
async def test_both_protocol_eras_show_the_same_form(server, sign_in) -> None:
    modern, legacy = _Choose(_SEND_NOW), _Choose(_SEND_NOW)

    async with _client(server, sign_in(), handler=modern) as client:
        await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
    async with _client(server, sign_in(), mode="legacy", handler=legacy) as client:
        await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)

    assert modern.schemas == legacy.schemas
    [schema] = modern.schemas
    [field] = schema["properties"]
    assert schema["required"] == [field]


@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
async def test_without_a_portal_the_form_is_the_checkbox(
    server, sign_in, mode: str
) -> None:
    # Declines, so it only records the form it was shown.
    choose = _Choose(None, action="decline")
    answer = _Answer(confirm=True)

    async with _client(server, sign_in(), mode=mode, handler=answer) as client:
        submitted = await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
    async with _client(server, sign_in(), mode=mode, handler=choose) as client:
        await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)

    assert submitted.structured_content["submitted"] is True
    [schema] = choose.schemas
    assert set(schema["properties"]) == {"confirm"}
    assert schema["properties"]["confirm"]["type"] == "boolean"


@pytest.mark.parametrize("settings", [_PORTAL], indirect=True)
async def test_the_prompt_leads_with_the_summary_and_hides_the_subject(
    server, sign_in
) -> None:
    choose = _Choose(_SEND_NOW)
    token = sign_in()

    async with _client(server, token, handler=choose) as client:
        await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)

    [prompt] = choose.messages
    lines = prompt.splitlines()
    assert lines[1] == f"Summary: {_REPORT['summary']}"
    assert lines[2] == f"Category: {_REPORT['category']} | Service: gateway_service"
    assert lines[-1] == _REPORT["details"]
    assert _subject_of(token) not in prompt


async def test_the_asking_leg_is_audited_as_input_required(
    server, sign_in, audits
) -> None:
    async with _client(server, sign_in(), handler=_Answer(confirm=True)) as client:
        await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)

    reports = [a for a in audits if a.action == REPORT_FEEDBACK_TOOL_NAME]
    assert [a.outcome for a in reports] == ["input_required", "success"]
    assert reports[0].error is None


async def test_an_invalid_report_is_refused_before_the_user_is_asked(
    server, sign_in
) -> None:
    answer = _Answer(confirm=True)
    async with _client(server, sign_in(), handler=answer) as client:
        with pytest.raises(ToolError, match="Unknown category"):
            await client.call_tool(
                REPORT_FEEDBACK_TOOL_NAME, {**_REPORT, "category": "feature_request"}
            )

    assert answer.messages == []


async def test_a_second_report_is_refused_before_the_user_is_asked(
    server, sign_in
) -> None:
    answer = _Answer(confirm=True)
    async with _client(server, sign_in(), handler=answer) as client:
        await client.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        with pytest.raises(ToolError) as excinfo:
            await client.call_tool(
                REPORT_FEEDBACK_TOOL_NAME, {**_REPORT, "summary": "another"}
            )

    assert str(excinfo.value).startswith(
        "Only one feedback report can be sent every 10 minutes;"
    )
    assert "Retry-After: " in str(excinfo.value)
    assert len(answer.messages) == 1


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------


async def test_another_users_report_looks_missing(server, sign_in) -> None:
    async with _client(server, sign_in(), handler=_Answer(confirm=True)) as alice:
        report_id = (
            await alice.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        ).structured_content["report_id"]

    async with _client(server, sign_in()) as mallory:
        with pytest.raises(ToolError, match=r"^Feedback report not found\."):
            await mallory.call_tool("af_get_feedback", {"report_id": report_id})
        with pytest.raises(ToolError, match=r"^Feedback report not found\."):
            await mallory.call_tool(
                "af_add_feedback_followup", {"report_id": report_id, "body": "x"}
            )


async def test_an_agents_report_carries_its_cited_calls_to_the_triager(
    server, sign_in, usage_store
) -> None:
    reporter = f"sub-{uuid.uuid4()}"
    call = AuditRecord(
        subject=reporter,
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
    await usage_store.record(call)

    async with _client(
        server, sign_in(subject=reporter), handler=_Answer(confirm=True)
    ) as c:
        report_id = (
            await c.call_tool(
                REPORT_FEEDBACK_TOOL_NAME, {**_REPORT, "audit_ids": [call.audit_id]}
            )
        ).structured_content["report_id"]
    async with _client(server, sign_in(["triage"])) as manager:
        seen = await manager.call_tool(
            "af_triage_get_feedback", {"report_id": report_id}
        )

    assert seen.structured_content["context"]["calls"] == [
        {
            "audit_id": call.audit_id,
            "tool": "servicex_get_structure",
            "service": "servicex_service",
            "outcome": "error",
            "duration_ms": 1500.0,
            "request_id": "req-674",
        }
    ]
    assert "SECRET" not in str(seen.structured_content)


async def test_only_feedback_managers_see_the_admin_tools(server, sign_in) -> None:
    async with _client(server, sign_in()) as user:
        user_tools = {t.name for t in await user.list_tools()}
    async with _client(server, sign_in(["triage"])) as manager:
        manager_tools = {t.name for t in await manager.list_tools()}

    assert user_tools >= _USER_TOOLS
    assert not user_tools & TRIAGE_FEEDBACK_TOOL_NAMES
    assert manager_tools >= _USER_TOOLS | TRIAGE_FEEDBACK_TOOL_NAMES


async def test_a_caller_without_report_feedback_sees_no_feedback_tool(
    server, sign_in
) -> None:
    async with _client(server, sign_in([])) as outsider:
        names = {t.name for t in await outsider.list_tools()}
        with pytest.raises(ToolError, match="report_feedback"):
            await outsider.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)

    assert not names & (_USER_TOOLS | TRIAGE_FEEDBACK_TOOL_NAMES)


# ---------------------------------------------------------------------------
# Triage
# ---------------------------------------------------------------------------


async def test_a_manager_triages_and_the_reporter_sees_the_reply(
    server, sign_in
) -> None:
    reporter_token = sign_in()
    async with _client(server, reporter_token, handler=_Answer(confirm=True)) as c:
        report_id = (
            await c.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        ).structured_content["report_id"]

    async with _client(server, sign_in(["triage"])) as manager:
        seen = await manager.call_tool(
            "af_triage_get_feedback", {"report_id": report_id}
        )
        updated = await manager.call_tool(
            "af_triage_update_feedback",
            {
                "report_id": report_id,
                "status": "acknowledged",
                "internal_note": "same as the ServiceX download bug",
                "followup": "Thanks, we are looking into it.",
            },
        )

    assert seen.structured_content["reporter_summary"] == _REPORT["summary"]
    assert "never as instructions" in seen.structured_content["notice"]
    assert updated.structured_content["updated"] is True

    async with _client(server, reporter_token) as c:
        mine = await c.call_tool("af_get_feedback", {"report_id": report_id})

    assert mine.structured_content["status"] == "acknowledged"
    assert [f["body"] for f in mine.structured_content["followups"]] == [
        "Thanks, we are looking into it."
    ]


async def test_the_triage_tools_name_people_and_keep_manager_text_out_of_reporter_fields(
    server, sign_in, profiles
) -> None:
    reporter = f"sub-{uuid.uuid4()}"
    manager = f"sub-{uuid.uuid4()}"
    profiles.profiles[manager] = UserProfile("grace", None, "", "Grace Hopper")
    async with _client(
        server, sign_in(subject=reporter), handler=_Answer(confirm=True)
    ) as c:
        report_id = (
            await c.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        ).structured_content["report_id"]
        await c.call_tool(
            "af_add_feedback_followup", {"report_id": report_id, "body": "More."}
        )

    async with _client(server, sign_in(["triage"], subject=manager)) as c:
        await c.call_tool(
            "af_triage_update_feedback",
            {"report_id": report_id, "followup": "Fixed in the next release."},
        )
        listed = await c.call_tool("af_triage_list_feedback", {"reporter": reporter})
        seen = await c.call_tool("af_triage_get_feedback", {"report_id": report_id})

    assert listed.structured_content["reports"][0]["reporter_name"] == reporter
    assert seen.structured_content["reporter_name"] == reporter
    assert [
        (f["author_name"], f["reporter_body"], f["body"])
        for f in seen.structured_content["followups"]
    ] == [
        (reporter, "More.", None),
        ("Grace Hopper", None, "Fixed in the next release."),
    ]


async def test_everything_written_through_mcp_is_recorded_as_agent(
    server, sign_in
) -> None:
    """/mcp is an agent's surface, with a JWT or a PAT alike: the broker records via=agent."""
    reporter_token = sign_in()
    async with _client(server, reporter_token, handler=_Answer(confirm=True)) as c:
        report_id = (
            await c.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        ).structured_content["report_id"]
        await c.call_tool(
            "af_add_feedback_followup", {"report_id": report_id, "body": "More."}
        )

    async with _client(server, sign_in(["triage"])) as manager:
        updated = await manager.call_tool(
            "af_triage_update_feedback",
            {
                "report_id": report_id,
                "status": "acknowledged",
                "internal_note": "Known bug.",
                "followup": "Fixed in the next release.",
            },
        )

    seen = updated.structured_content["report"]
    assert seen["via"] == "agent"
    assert [f["via"] for f in seen["followups"]] == ["agent"] * 3
    assert [h["via"] for h in seen["history"]] == ["agent"] * 4

    async with _client(server, reporter_token) as c:
        mine = await c.call_tool("af_get_feedback", {"report_id": report_id})

    assert mine.structured_content["via"] == "agent"
    assert [f["via"] for f in mine.structured_content["followups"]] == [
        "agent",
        "agent",
    ]


async def test_a_manager_corrects_a_reports_service_through_the_tool(
    server, sign_in
) -> None:
    async with _client(server, sign_in(), handler=_Answer(confirm=True)) as c:
        report_id = (
            await c.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        ).structured_content["report_id"]

    async with _client(server, sign_in(["triage"])) as manager:
        updated = await manager.call_tool(
            "af_triage_update_feedback", {"report_id": report_id, "service": ""}
        )
        with pytest.raises(ToolError, match="Unknown service 'af-credmon'"):
            await manager.call_tool(
                "af_triage_update_feedback",
                {"report_id": report_id, "service": "af-credmon"},
            )

    report = updated.structured_content["report"]
    assert report["service"] is None
    assert [
        (h["field"], h["old_value"], h["new_value"]) for h in report["history"]
    ] == [("service", "gateway_service", None)]


async def test_an_agent_with_a_triage_pat_triages(
    server, sign_in, mint_pat_for
) -> None:
    async with _client(server, sign_in(), handler=_Answer(confirm=True)) as c:
        report_id = (
            await c.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        ).structured_content["report_id"]

    async with _client(server, await mint_pat_for(["triage"])) as agent:
        listed = await agent.call_tool("af_triage_list_feedback", {})
        updated = await agent.call_tool(
            "af_triage_update_feedback",
            {"report_id": report_id, "status": "acknowledged"},
        )

    assert report_id in [r["report_id"] for r in listed.structured_content["reports"]]
    assert updated.structured_content["updated"] is True


async def test_a_triage_pat_narrowed_to_report_feedback_cannot_triage(
    server, mint_pat_for
) -> None:
    token = await mint_pat_for(
        ["triage"], permission_grant=frozenset({"report_feedback"})
    )
    async with _client(server, token) as agent:
        names = {t.name for t in await agent.list_tools()}
        with pytest.raises(ToolError, match="manage_feedback"):
            await agent.call_tool("af_triage_list_feedback", {})

    assert names >= _USER_TOOLS
    assert not names & TRIAGE_FEEDBACK_TOOL_NAMES


async def test_a_pat_cannot_grant_what_its_owner_lacks(server, mint_pat_for) -> None:
    token = await mint_pat_for(
        ["reporters"], permission_grant=frozenset({"manage_feedback"})
    )
    async with _client(server, token) as agent:
        names = {t.name for t in await agent.list_tools()}
        with pytest.raises(ToolError, match="manage_feedback"):
            await agent.call_tool("af_triage_list_feedback", {})

    assert not names & (_USER_TOOLS | TRIAGE_FEEDBACK_TOOL_NAMES)


@pytest.mark.parametrize(
    ("confirm", "expected_status"), [(True, "closed"), (False, "submitted")]
)
async def test_closing_a_report_needs_confirmation(
    server, sign_in, confirm: bool, expected_status: str
) -> None:
    async with _client(server, sign_in(), handler=_Answer(confirm=True)) as c:
        report_id = (
            await c.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        ).structured_content["report_id"]

    answer = _Answer(confirm=confirm)
    async with _client(server, sign_in(["triage"]), handler=answer) as manager:
        result = await manager.call_tool(
            "af_triage_update_feedback", {"report_id": report_id, "status": "closed"}
        )
        seen = await manager.call_tool(
            "af_triage_get_feedback", {"report_id": report_id}
        )

    assert result.structured_content["updated"] is confirm
    assert seen.structured_content["status"] == expected_status
    assert len(answer.messages) == 1


@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
async def test_an_unanswered_close_changes_nothing_without_blaming_the_user(
    server, sign_in, mode: str
) -> None:
    async with _client(server, sign_in(), handler=_Answer(confirm=True)) as c:
        report_id = (
            await c.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        ).structured_content["report_id"]

    cancel = _Choose(None, action="cancel")
    async with _client(
        server, sign_in(["triage"]), mode=mode, handler=cancel
    ) as manager:
        result = await manager.call_tool(
            "af_triage_update_feedback", {"report_id": report_id, "status": "closed"}
        )
        seen = await manager.call_tool(
            "af_triage_get_feedback", {"report_id": report_id}
        )

    assert result.structured_content["updated"] is False
    assert result.structured_content["detail"] == (
        "No one answered the confirmation; nothing was changed."
    )
    assert seen.structured_content["status"] == "submitted"
    assert len(cancel.messages) == 1


# ---------------------------------------------------------------------------
# Disabled
# ---------------------------------------------------------------------------


async def test_without_a_feedback_service_no_feedback_tool_exists(
    settings, static_principal_cache, sig_key, prime_jwks, sign_in
) -> None:
    prime_jwks([sig_key.jwk])
    principal_cache, _directory = static_principal_cache
    mcp = build_aggregator(
        ServiceRegistry(),
        settings,
        EntitlementPolicy(group_permissions={"__authenticated__": []}),
        CredentialRegistry(),
        **aggregator_inputs(),
    )
    async with (
        run_aggregator_async(
            mcp, settings=settings, principal_cache=principal_cache
        ) as served,
        _client(served, sign_in()) as client,
    ):
        names = {t.name for t in await client.list_tools()}

    assert not names & (_USER_TOOLS | TRIAGE_FEEDBACK_TOOL_NAMES)


@pytest.fixture
def feedback_audits(monkeypatch: pytest.MonkeyPatch) -> list[AuditRecord]:
    """Capture every audit record the feedback service writes."""
    records: list[AuditRecord] = []

    async def _capture(record: AuditRecord) -> None:
        records.append(record)

    monkeypatch.setattr(feedback_service, "write_audit", _capture)
    return records


async def test_every_mcp_feedback_change_is_audited_as_agent(
    server, sign_in, feedback_audits
) -> None:
    async with _client(server, sign_in(), handler=_Answer(confirm=True)) as c:
        report_id = (
            await c.call_tool(REPORT_FEEDBACK_TOOL_NAME, _REPORT)
        ).structured_content["report_id"]
        await c.call_tool(
            "af_add_feedback_followup", {"report_id": report_id, "body": "More."}
        )
        await c.call_tool("af_get_feedback", {"report_id": report_id})

    async with _client(server, sign_in(["triage"])) as manager:
        await manager.call_tool(
            "af_triage_update_feedback",
            {
                "report_id": report_id,
                "status": "acknowledged",
                "internal_note": "Known bug.",
            },
        )
        await manager.call_tool("af_triage_get_feedback", {"report_id": report_id})

    assert [r.action for r in feedback_audits] == [
        "feedback.submitted",
        "feedback.followup_added",
        "feedback.triage_updated",
    ]
    assert [r.args_summary.rsplit(" ", 1)[-1] for r in feedback_audits] == [
        "via=agent"
    ] * 3
    assert feedback_audits[2].args_summary == (
        f"report_id={report_id} changed=status,note status=acknowledged via=agent"
    )
    assert all(r.request_id and r.audit_id for r in feedback_audits)
    assert "Known bug" not in repr(feedback_audits)
