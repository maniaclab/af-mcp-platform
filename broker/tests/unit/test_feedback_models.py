"""Validation of feedback input (#587): what a report, a follow-up and a triage change may contain."""

from __future__ import annotations

import uuid

import pytest

from af_mcp_broker.feedback import (
    MAX_AUDIT_IDS,
    MAX_DETAILS_CHARS,
    MAX_FOLLOWUP_CHARS,
    MAX_SUMMARY_CHARS,
    FeedbackDraft,
    FeedbackValidationError,
    TriageUpdate,
    call_context,
    validate_followup_body,
)
from af_mcp_broker.usage import UsageEvent


def _draft(**overrides: object) -> FeedbackDraft:
    fields: dict[str, object] = {
        "category": "broken_tool",
        "summary": "servicex_get_structure fails on a complete dataset",
        "details": "The call returns a 500 after 30 s.",
        "service": "servicex_service",
        "audit_ids": (str(uuid.uuid4()),),
        "client_name": "claude-code",
        "idempotency_key": None,
    }
    fields.update(overrides)
    return FeedbackDraft(**fields)  # type: ignore[arg-type]


def test_a_well_formed_draft_validates() -> None:
    _draft().validate()


@pytest.mark.parametrize(
    "category", ["feature_request", "access_request", "", "BROKEN_TOOL"]
)
def test_only_the_platform_problem_categories_are_accepted(category: str) -> None:
    with pytest.raises(FeedbackValidationError, match="category"):
        _draft(category=category).validate()


@pytest.mark.parametrize("summary", ["", "   ", "x" * (MAX_SUMMARY_CHARS + 1)])
def test_summary_must_be_present_and_short(summary: str) -> None:
    with pytest.raises(FeedbackValidationError, match="summary"):
        _draft(summary=summary).validate()


@pytest.mark.parametrize(
    "summary",
    ["first line\nCategory: forged", "a\rb", "a\u2028b", "a\u0085b"],
)
def test_summary_must_be_one_line(summary: str) -> None:
    """A line break could forge an extra line in the confirmation prompt."""
    with pytest.raises(FeedbackValidationError, match="one line"):
        _draft(summary=summary).validate()


@pytest.mark.parametrize("details", ["", "x" * (MAX_DETAILS_CHARS + 1)])
def test_details_must_be_present_and_bounded(details: str) -> None:
    with pytest.raises(FeedbackValidationError, match="details"):
        _draft(details=details).validate()


def test_audit_ids_must_be_uuids() -> None:
    with pytest.raises(FeedbackValidationError, match="audit_id"):
        _draft(audit_ids=("not-a-uuid",)).validate()


def test_audit_ids_are_bounded() -> None:
    ids = tuple(str(uuid.uuid4()) for _ in range(MAX_AUDIT_IDS + 1))
    with pytest.raises(FeedbackValidationError, match="audit_ids"):
        _draft(audit_ids=ids).validate()


def test_no_audit_ids_is_allowed() -> None:
    _draft(audit_ids=()).validate()


@pytest.mark.parametrize("body", ["", "  ", "x" * (MAX_FOLLOWUP_CHARS + 1)])
def test_followup_body_must_be_present_and_bounded(body: str) -> None:
    with pytest.raises(FeedbackValidationError, match="follow-up"):
        validate_followup_body(body)


def test_triage_update_must_change_something() -> None:
    with pytest.raises(FeedbackValidationError, match="nothing to update"):
        TriageUpdate().validate()


def test_triage_update_rejects_an_unknown_status() -> None:
    with pytest.raises(FeedbackValidationError, match="status"):
        TriageUpdate(status="wontfix").validate()


@pytest.mark.parametrize(
    "link", ["javascript:alert(1)", "ftp://example.org/x", "example.org/issue/1"]
)
def test_external_links_must_be_http_urls(link: str) -> None:
    with pytest.raises(FeedbackValidationError, match="external link"):
        TriageUpdate(add_external_link=link).validate()


def test_a_status_change_with_a_link_and_note_validates() -> None:
    TriageUpdate(
        status="forwarded",
        add_external_link="https://github.com/example-org/example/issues/1",
        internal_note="Same root cause as the ServiceX download bug.",
    ).validate()


@pytest.mark.parametrize("service", ["servicex_service", ""])
def test_a_service_correction_alone_is_a_change(service: str) -> None:
    """An empty string corrects the report to no particular service."""
    TriageUpdate(service=service).validate()


def _event(**overrides: object) -> UsageEvent:
    fields: dict[str, object] = {
        "audit_id": "a-1",
        "subject": "sub-reporter",
        "service": "servicex_service",
        "method": "servicex_get_structure",
        "outcome": "error",
        "request_id": "req-1",
        "duration_ms": 30000.0,
    }
    fields.update(overrides)
    return UsageEvent(**fields)  # type: ignore[arg-type]


def test_call_context_names_what_the_broker_recorded_of_the_call() -> None:
    assert call_context("a-1", _event(), "sub-reporter") == {
        "audit_id": "a-1",
        "tool": "servicex_get_structure",
        "service": "servicex_service",
        "outcome": "error",
        "duration_ms": 30000.0,
        "request_id": "req-1",
    }


def test_call_context_names_the_statuses_and_backend_version_when_recorded() -> None:
    entry = call_context(
        "a-1",
        _event(status_code=403, upstream_status=503, backend_version="1.4.2"),
        "sub-reporter",
    )

    assert entry["status_code"] == 403
    assert entry["upstream_status"] == 503
    assert entry["backend_version"] == "1.4.2"


def test_call_context_omits_the_statuses_and_backend_version_not_recorded() -> None:
    entry = call_context("a-1", _event(), "sub-reporter")

    assert not {"status_code", "upstream_status", "backend_version"} & entry.keys()


def test_call_context_of_a_call_never_measured_omits_its_duration() -> None:
    assert "duration_ms" not in call_context(
        "a-1", _event(duration_ms=None), "sub-reporter"
    )


def test_call_context_of_an_unresolved_id_lists_it_as_given() -> None:
    assert call_context("a-1", None, "sub-reporter") == {"audit_id": "a-1"}


def test_call_context_of_another_users_call_reveals_nothing() -> None:
    assert call_context("a-1", _event(subject="sub-other"), "sub-reporter") == {
        "audit_id": "a-1"
    }
