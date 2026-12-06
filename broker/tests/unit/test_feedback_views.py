"""How a feedback report is shown to feedback managers (#587): readable names beside subjects, and reporter text kept apart from manager text."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from af_mcp_broker.feedback import FeedbackReport, Followup, HistoryEntry
from af_mcp_broker.feedback.views import (
    report_view,
    triage_summary_views,
    triage_view,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

_REPORTER = "sub-reporter"
_MANAGER = "sub-manager"


def _report() -> FeedbackReport:
    return FeedbackReport(
        report_id="4b7b0e1e-0f2f-4f43-9a51-0c6a2b7d1e11",
        reporter_subject=_REPORTER,
        category="broken_tool",
        service=None,
        summary="A tool fails",
        details="It returns a 500.",
        audit_ids=(),
        context={"broker_version": "9.9.9"},
        created_at=1.0,
        status="acknowledged",
        classification=None,
        external_links=(),
        updated_at=3.0,
        via="agent",
        followups=(
            Followup(
                followup_id="f1",
                author_subject=_REPORTER,
                author_role="reporter",
                body="Still failing.",
                internal=False,
                created_at=2.0,
                via="agent",
            ),
            Followup(
                followup_id="f2",
                author_subject=_MANAGER,
                author_role="manager",
                body="Same bug as last week.",
                internal=True,
                created_at=3.0,
                via="human",
            ),
        ),
        history=(
            HistoryEntry(
                actor_subject=_MANAGER,
                field="status",
                old_value="submitted",
                new_value="acknowledged",
                at=3.0,
                via="human",
            ),
            HistoryEntry(
                actor_subject=_MANAGER,
                field="classification",
                old_value=None,
                new_value="servicex-client",
                at=3.0,
                via="agent",
            ),
        ),
    )


class _Names:
    """A name lookup that knows the manager only, and records what it was asked."""

    def __init__(self) -> None:
        self.asked: list[set[str]] = []

    async def __call__(self, subjects: Collection[str]) -> Mapping[str, str]:
        self.asked.append(set(subjects))
        return {_MANAGER: "Grace Hopper"}


async def test_the_triage_view_names_every_person_with_the_subject_as_fallback() -> (
    None
):
    names = _Names()

    view = await triage_view(_report(), names)

    assert names.asked == [{_REPORTER, _MANAGER}]
    assert view.reporter_name == _REPORTER
    assert [f.author_name for f in view.followups] == [_REPORTER, "Grace Hopper"]
    assert [h.actor_name for h in view.history] == ["Grace Hopper", "Grace Hopper"]


async def test_reporter_text_is_reporter_body_and_manager_text_is_body() -> None:
    view = await triage_view(_report(), _Names())

    reporter, manager = view.followups
    assert (reporter.reporter_body, reporter.body) == ("Still failing.", None)
    assert (manager.reporter_body, manager.body) == (None, "Same bug as last week.")


async def test_a_page_of_summaries_asks_for_names_once() -> None:
    names = _Names()

    views = await triage_summary_views([_report(), _report()], names)

    assert names.asked == [{_REPORTER}]
    assert [v.reporter_name for v in views] == [_REPORTER, _REPORTER]


def test_the_reporters_own_view_carries_no_names_or_subjects() -> None:
    view = report_view(_report())
    fields = set(view.model_dump()) | set(view.followups[0].model_dump())

    assert not {f for f in fields if f.endswith(("_name", "_subject"))}


async def test_the_triage_view_says_how_every_entry_was_written() -> None:
    view = await triage_view(_report(), _Names())

    assert view.via == "agent"
    assert [(f.author_name, f.via) for f in view.followups] == [
        (_REPORTER, "agent"),
        ("Grace Hopper", "human"),
    ]
    assert [(h.actor_name, h.via) for h in view.history] == [
        ("Grace Hopper", "human"),
        ("Grace Hopper", "agent"),
    ]


def test_the_reporters_own_view_says_how_the_report_and_followups_were_written() -> (
    None
):
    view = report_view(_report())

    assert view.via == "agent"
    assert [f.via for f in view.followups] == ["agent", "human"]


async def test_every_view_refuses_an_entry_without_via() -> None:
    own = report_view(_report())
    triage = await triage_view(_report(), _Names())

    for view in (own, own.followups[0], triage, triage.followups[0], triage.history[0]):
        with pytest.raises(ValidationError, match="via"):
            type(view).model_validate({**view.model_dump(), "via": None})
