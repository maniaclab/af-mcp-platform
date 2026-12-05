"""The confirmation text ``af_report_feedback`` shows before a report is sent.

Clients show only the first few lines of a long prompt, so the order of its
lines is part of what the user can read before deciding.
"""

from __future__ import annotations

import pytest

from af_mcp_broker.feedback import FeedbackDraft
from af_mcp_broker.mcp.feedback_tools import _submission_prompt

_AUDIT_ID = "0b6f6c2e-6d0e-4f4e-9a59-2f8f3c1d2a10"


@pytest.fixture
def draft() -> FeedbackDraft:
    return FeedbackDraft(
        category="broken_tool",
        summary="servicex_get_structure returns a 500",
        details="Called with a PHYSLITE dataset.\nIt fails after 30 s.",
        service="servicex",
        audit_ids=(_AUDIT_ID,),
        client_name="claude-code",
        idempotency_key=None,
    )


def test_the_prompt_leads_with_the_summary_then_category_and_service(draft) -> None:
    lines = _submission_prompt(draft, "9.9.9").splitlines()

    assert lines[:3] == [
        "Send this feedback report to the facility's feedback managers?",
        "Summary: servicex_get_structure returns a 500",
        "Category: broken_tool | Service: servicex",
    ]


def test_the_details_come_last(draft) -> None:
    prompt = _submission_prompt(draft, "9.9.9")

    assert prompt.endswith(
        "Details:\nCalled with a PHYSLITE dataset.\nIt fails after 30 s."
    )


def test_the_prompt_shows_everything_the_report_stores_except_the_reporter(
    draft,
) -> None:
    prompt = _submission_prompt(draft, "9.9.9")

    for shown in (_AUDIT_ID, "9.9.9", "claude-code"):
        assert shown in prompt
    assert "Reporter" not in prompt
    assert "Only you and the feedback managers can read it." in prompt


def test_missing_optional_fields_are_named(draft) -> None:
    bare = FeedbackDraft(
        category=draft.category,
        summary=draft.summary,
        details=draft.details,
        service=None,
        audit_ids=(),
        client_name=None,
        idempotency_key=None,
    )

    prompt = _submission_prompt(bare, "9.9.9")

    assert "Service: (none)" in prompt
    assert "Audit ids: (none)" in prompt
    assert "Client: (not reported)" in prompt
