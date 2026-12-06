from __future__ import annotations

from af_mcp_broker.errors import BrokerError


class FeedbackError(BrokerError):
    """Base of the feedback inbox's expected failures; ``detail`` is safe to show the caller."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class FeedbackNotFoundError(FeedbackError):
    """No report the caller may see has this id.

    Raised alike for an id that does not exist, a malformed id, and another
    user's report, so a caller cannot probe which ids exist.
    """

    def __init__(self) -> None:
        super().__init__("Feedback report not found.")


class FeedbackDraftNotFoundError(FeedbackError):
    """No draft the caller may see has this id: it never existed, has expired, was sent or discarded, or belongs to another user."""

    def __init__(self) -> None:
        super().__init__(
            "Feedback draft not found. Drafts last seven days, and a sent or "
            "discarded draft is gone."
        )


class FeedbackValidationError(FeedbackError):
    """The caller's input breaks a feedback rule (category, size, format)."""


class FeedbackForbiddenError(FeedbackError):
    """The caller may not use a feedback manager function."""


class FeedbackConflictError(FeedbackError):
    """A triage change named the report's ``updated_at`` as read, and the report has changed since."""

    def __init__(self) -> None:
        super().__init__(
            "This report changed since you loaded it. "
            "Reload it and make your change again."
        )


class FeedbackRateLimitedError(FeedbackError):
    """The caller sent a report less than the submission interval ago; *retry_after_seconds* is the wait."""

    def __init__(self, detail: str, *, retry_after_seconds: int) -> None:
        super().__init__(detail)
        self.retry_after_seconds = retry_after_seconds
