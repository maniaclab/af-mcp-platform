"""``confirm_action``: the plain checkbox and the two-way choice, on both prompting routes.

The route is fixed by patching ``prompt_route``, so each test drives one
branch with a fake context instead of a negotiated client session.
"""

from __future__ import annotations

from typing import Any

import mcp_types
import pytest
import structlog.testing
from fastmcp.server.elicitation import (
    AcceptedElicitation,
    CancelledElicitation,
    DeclinedElicitation,
)

from af_mcp_broker.mcp import confirmation
from af_mcp_broker.mcp.confirmation import (
    CONFIRM_REQUEST_KEY,
    Choice,
    Confirmation,
    confirm_action,
)
from af_mcp_broker.mcp.input_required import PromptRoute

_CHOICE = Choice(proceed="Send now", alternative="Review in the portal first")
_PROMPT = "Do the thing?"
_SUBJECT = "sub-abc"


class _FakeContext:
    """Answers a handshake-era elicitation with *elicited*, and carries a continuation's state and responses."""

    def __init__(
        self,
        *,
        elicited: Any = None,
        request_state: str | None = None,
        input_responses: dict[str, Any] | None = None,
    ) -> None:
        self._elicited = elicited
        self.request_state = request_state
        self.input_responses = input_responses
        self.elicit_calls: list[dict[str, Any]] = []

    async def elicit(self, message: str, response_type: Any = None, **kwargs: Any):  # type: ignore[no-untyped-def]
        self.elicit_calls.append(
            {"message": message, "response_type": response_type, **kwargs}
        )
        return self._elicited


@pytest.fixture
def route(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """Return a setter fixing the route ``confirm_action`` takes."""

    def _set(value: PromptRoute) -> None:
        monkeypatch.setattr(
            confirmation, "prompt_route", lambda ctx, *, can_seal_state: value
        )

    return _set


async def _ask(ctx: _FakeContext, choice: Choice | None) -> Any:
    return await confirm_action(
        ctx,  # type: ignore[arg-type]
        subject=_SUBJECT,
        prompt=_PROMPT,
        can_seal_state=True,
        choice=choice,
    )


# ---------------------------------------------------------------------------
# The multi-round-trip route: the first leg's form, then the answer.
# ---------------------------------------------------------------------------


def _first_leg_schema(result: Any) -> dict[str, Any]:
    assert isinstance(result, mcp_types.InputRequiredResult)
    assert result.input_requests is not None
    params = result.input_requests[CONFIRM_REQUEST_KEY].params
    assert isinstance(params, mcp_types.ElicitRequestFormParams)
    assert params.message == _PROMPT
    return params.requested_schema


async def test_without_a_choice_the_first_leg_is_the_checkbox(route) -> None:
    route(PromptRoute.INPUT_REQUIRED)

    schema = _first_leg_schema(await _ask(_FakeContext(), None))

    assert schema == {
        "type": "object",
        "properties": {
            "confirm": {
                "type": "boolean",
                "title": "Confirm",
                "description": "Check to go ahead; leave unchecked to cancel.",
            }
        },
        "required": ["confirm"],
    }


async def test_with_a_choice_the_first_leg_is_one_required_single_select(
    route,
) -> None:
    route(PromptRoute.INPUT_REQUIRED)

    schema = _first_leg_schema(await _ask(_FakeContext(), _CHOICE))

    [(field, prop)] = schema["properties"].items()
    assert schema["type"] == "object"
    assert schema["required"] == [field]
    assert prop["type"] == "string"
    assert prop["enum"] == ["Send now", "Review in the portal first"]
    # No default: the user picks one explicitly.
    assert "default" not in prop


def _continuation(
    response: mcp_types.ElicitResult, *, prompt: str = _PROMPT
) -> _FakeContext:
    return _FakeContext(
        request_state=confirmation._state(_SUBJECT, prompt),
        input_responses={CONFIRM_REQUEST_KEY: response},
    )


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            mcp_types.ElicitResult(action="accept", content={"value": "Send now"}),
            Confirmation.CONFIRMED,
        ),
        (
            mcp_types.ElicitResult(
                action="accept", content={"value": "Review in the portal first"}
            ),
            Confirmation.ALTERNATIVE,
        ),
        (
            mcp_types.ElicitResult(action="accept", content={"value": "Something"}),
            Confirmation.DECLINED,
        ),
        (mcp_types.ElicitResult(action="decline"), Confirmation.DECLINED),
        (mcp_types.ElicitResult(action="cancel"), Confirmation.UNANSWERED),
        (
            mcp_types.ElicitResult(action="accept", content={"confirm": True}),
            Confirmation.DECLINED,
        ),
    ],
    ids=["proceed", "alternative", "unknown", "declined", "cancelled", "checkbox"],
)
async def test_the_continuation_answers_the_choice(
    route, response: mcp_types.ElicitResult, expected: Confirmation
) -> None:
    route(PromptRoute.INPUT_REQUIRED)

    assert await _ask(_continuation(response), _CHOICE) is expected


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            mcp_types.ElicitResult(action="accept", content={"confirm": True}),
            Confirmation.CONFIRMED,
        ),
        (
            mcp_types.ElicitResult(action="accept", content={"confirm": False}),
            Confirmation.DECLINED,
        ),
        (mcp_types.ElicitResult(action="decline"), Confirmation.DECLINED),
        (mcp_types.ElicitResult(action="cancel"), Confirmation.UNANSWERED),
        (
            mcp_types.ElicitResult(
                action="accept", content={"value": "Review in the portal first"}
            ),
            Confirmation.DECLINED,
        ),
    ],
    ids=["checked", "unchecked", "declined", "cancelled", "choice-value"],
)
async def test_the_continuation_answers_the_checkbox(
    route, response: mcp_types.ElicitResult, expected: Confirmation
) -> None:
    route(PromptRoute.INPUT_REQUIRED)

    assert await _ask(_continuation(response), None) is expected


@pytest.mark.parametrize("choice", [None, _CHOICE], ids=["checkbox", "choice"])
async def test_a_continuation_without_a_response_is_unanswered(
    route, choice: Choice | None
) -> None:
    """The client came back for this prompt but carried no answer to it."""
    route(PromptRoute.INPUT_REQUIRED)
    ctx = _FakeContext(
        request_state=confirmation._state(_SUBJECT, _PROMPT), input_responses={}
    )

    assert await _ask(ctx, choice) is Confirmation.UNANSWERED


async def test_an_answer_to_another_prompt_asks_again(route) -> None:
    route(PromptRoute.INPUT_REQUIRED)
    stale = _continuation(
        mcp_types.ElicitResult(action="accept", content={"value": "Send now"}),
        prompt="Something else?",
    )

    assert isinstance(await _ask(stale, _CHOICE), mcp_types.InputRequiredResult)


# ---------------------------------------------------------------------------
# The handshake-era route: one elicitation within the request.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("elicited", "expected"),
    [
        (AcceptedElicitation(data="Send now"), Confirmation.CONFIRMED),
        (
            AcceptedElicitation(data="Review in the portal first"),
            Confirmation.ALTERNATIVE,
        ),
        (DeclinedElicitation(), Confirmation.DECLINED),
        (CancelledElicitation(), Confirmation.UNANSWERED),
    ],
    ids=["proceed", "alternative", "declined", "cancelled"],
)
async def test_the_elicitation_offers_the_choice(
    route, elicited: Any, expected: Confirmation
) -> None:
    route(PromptRoute.ELICIT)
    ctx = _FakeContext(elicited=elicited)

    assert await _ask(ctx, _CHOICE) is expected
    [call] = ctx.elicit_calls
    assert call["message"] == _PROMPT
    assert call["response_type"] == ["Send now", "Review in the portal first"]


async def test_the_elicitation_without_a_choice_is_the_checkbox(route) -> None:
    route(PromptRoute.ELICIT)
    ctx = _FakeContext(
        elicited=AcceptedElicitation(data=confirmation._ConfirmForm(confirm=True))
    )

    assert await _ask(ctx, None) is Confirmation.CONFIRMED
    assert ctx.elicit_calls[0]["response_type"] is confirmation._ConfirmForm


@pytest.mark.parametrize(
    ("elicited", "expected"),
    [
        (
            AcceptedElicitation(data=confirmation._ConfirmForm(confirm=False)),
            Confirmation.DECLINED,
        ),
        (DeclinedElicitation(), Confirmation.DECLINED),
        (CancelledElicitation(), Confirmation.UNANSWERED),
    ],
    ids=["unchecked", "declined", "cancelled"],
)
async def test_the_elicitation_checkbox_tells_a_decline_from_no_answer(
    route, elicited: Any, expected: Confirmation
) -> None:
    route(PromptRoute.ELICIT)

    assert await _ask(_FakeContext(elicited=elicited), None) is expected


async def test_a_failed_elicitation_is_unanswered_and_logged(route) -> None:
    route(PromptRoute.ELICIT)

    class _Broken(_FakeContext):
        async def elicit(self, message: str, response_type: Any = None, **kwargs: Any):  # type: ignore[no-untyped-def]
            raise RuntimeError("transport closed")

    with structlog.testing.capture_logs() as logs:
        answer = await _ask(_Broken(), _CHOICE)

    assert answer is Confirmation.UNANSWERED
    assert [(e["event"], e["log_level"], e["exc_type"]) for e in logs] == [
        ("mcp.confirmation_elicit_failed", "warning", "RuntimeError")
    ]


async def test_a_client_that_cannot_be_asked_is_unsupported(route) -> None:
    route(PromptRoute.PLAIN)

    assert await _ask(_FakeContext(), _CHOICE) is Confirmation.UNSUPPORTED
