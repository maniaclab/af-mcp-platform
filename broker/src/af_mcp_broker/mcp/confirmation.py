"""Ask the user to confirm a gateway tool's action before it happens (issue #587).

The feedback tools send nothing until the user has seen exactly what will be
stored and accepted it. How the question is asked depends on what the client
negotiated, through ``input_required.prompt_route`` (the one place that
branches on protocol era and capability):

- 2026-07-28+ clients: the tool returns an input-required result carrying a
  one-field form and a ``request_state``; the client asks the user and calls
  the tool again with the answer. The state names the caller and a digest of
  the prompt, so an answer only confirms the exact text that was shown to
  that caller. The MCP transport seals it, and it is not sealed by the
  broker's portal-prompt codec, so ``AuthorizationMiddleware`` passes it to
  the tool as the tool's own continuation.
- Handshake-era clients: a form-mode elicitation within the same request.
- Any other client: ``Confirmation.UNSUPPORTED``. The caller refuses the
  action; it never proceeds without a confirmation.

On either route an explicit decline (a declined form, an unchecked box, no
option picked) is ``DECLINED``, and no answer at all (a cancelled form, a
missing response, a failed round trip) is ``UNANSWERED``. They differ because
an unattended client, with no one to ask, cancels every prompt: a caller can
then keep the work for the user to review instead of reporting that the user
said no.

The form is a checkbox or, when the caller passes a ``Choice``, one
single-select between two ways to go ahead. The single-select is a plain
string ``enum``: the one enum shape every elicitation schema revision
accepts, including the 2025-06-18 one handshake-era clients speak (the titled
``oneOf`` form came later).
"""

from __future__ import annotations

import dataclasses
import enum
import hashlib
from typing import TYPE_CHECKING, Any

import mcp_types
import structlog
from fastmcp.server.elicitation import AcceptedElicitation, DeclinedElicitation
from pydantic import BaseModel, Field

from af_mcp_broker.mcp.input_required import PromptRoute, prompt_route

if TYPE_CHECKING:
    from fastmcp.server.context import Context

logger = structlog.get_logger(__name__)

CONFIRM_REQUEST_KEY = "confirm_action"
_CONFIRM_FIELD = "confirm"
# One boolean field: an empty schema leaves some clients rendering an empty,
# non-functional form.
_CONFIRM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        _CONFIRM_FIELD: {
            "type": "boolean",
            "title": "Confirm",
            "description": "Check to go ahead; leave unchecked to cancel.",
        }
    },
    "required": [_CONFIRM_FIELD],
}
_STATE_PREFIX = "af-confirm/v1:"
# fastmcp names the field of its single-select shorthand ``value``; the
# multi-round-trip form uses the same name, so both routes show one form.
_CHOICE_FIELD = "value"
_CHOICE_TITLE = "Choose"
_CHOICE_DESCRIPTION = "Pick how to go ahead; decline or cancel to do nothing."


class _ConfirmForm(BaseModel):
    """The handshake-era form: the same single field as ``_CONFIRM_SCHEMA``."""

    confirm: bool = Field(
        title="Confirm",
        description="Check to go ahead; leave unchecked to cancel.",
    )


class Confirmation(enum.Enum):
    """The user's answer, or that the client cannot be asked."""

    CONFIRMED = "confirmed"
    # The user picked the caller's ``Choice.alternative``.
    ALTERNATIVE = "alternative"
    DECLINED = "declined"
    # No one answered: the form was cancelled, the response is missing, or
    # the round trip failed.
    UNANSWERED = "unanswered"
    UNSUPPORTED = "unsupported"


@dataclasses.dataclass(frozen=True)
class Choice:
    """Two ways to go ahead, offered as one single-select in place of the checkbox.

    *proceed* is answered as ``CONFIRMED`` and *alternative* as
    ``ALTERNATIVE``; each is both the option's value and the text the user
    sees.
    """

    proceed: str
    alternative: str

    @property
    def options(self) -> list[str]:
        """The options, in the order the form lists them."""
        return [self.proceed, self.alternative]

    def schema(self) -> dict[str, Any]:
        """Return the form: the schema fastmcp sends for ``options`` on the handshake-era route."""
        return {
            "type": "object",
            "properties": {
                _CHOICE_FIELD: {
                    "type": "string",
                    "title": _CHOICE_TITLE,
                    "description": _CHOICE_DESCRIPTION,
                    "enum": self.options,
                }
            },
            "required": [_CHOICE_FIELD],
        }

    def answer(self, value: object) -> Confirmation:
        """Map the picked *value* to the answer; anything else is a decline."""
        if value == self.proceed:
            return Confirmation.CONFIRMED
        if value == self.alternative:
            return Confirmation.ALTERNATIVE
        return Confirmation.DECLINED


def _state(subject: str, prompt: str) -> str:
    digest = hashlib.sha256(f"{subject}\0{prompt}".encode()).hexdigest()
    return f"{_STATE_PREFIX}{digest}"


def _checkbox_answer(value: object) -> Confirmation:
    return Confirmation.CONFIRMED if value is True else Confirmation.DECLINED


def _response_answer(response: object, choice: Choice | None) -> Confirmation:
    """Answer a multi-round-trip *response*: only an accepted form can go ahead; a cancel or no response is ``UNANSWERED``."""
    if not isinstance(response, mcp_types.ElicitResult) or response.action == "cancel":
        return Confirmation.UNANSWERED
    if not (response.action == "accept" and isinstance(response.content, dict)):
        return Confirmation.DECLINED
    if choice is None:
        return _checkbox_answer(response.content.get(_CONFIRM_FIELD))
    return choice.answer(response.content.get(_CHOICE_FIELD))


async def _elicit_answer(
    ctx: Context, prompt: str, choice: Choice | None
) -> Confirmation:
    """Ask a handshake-era client within the request; a decline is ``DECLINED`` and a cancel ``UNANSWERED``."""
    if choice is None:
        result = await ctx.elicit(prompt, response_type=_ConfirmForm)
        if isinstance(result, AcceptedElicitation):
            return _checkbox_answer(result.data.confirm)
        return _not_accepted(result)
    chosen = await ctx.elicit(
        prompt,
        response_type=choice.options,
        response_title=_CHOICE_TITLE,
        response_description=_CHOICE_DESCRIPTION,
    )
    if isinstance(chosen, AcceptedElicitation):
        return choice.answer(chosen.data)
    return _not_accepted(chosen)


def _not_accepted(result: object) -> Confirmation:
    """Answer an elicitation the user did not accept: declined, or cancelled (``UNANSWERED``)."""
    if isinstance(result, DeclinedElicitation):
        return Confirmation.DECLINED
    return Confirmation.UNANSWERED


async def confirm_action(
    ctx: Context,
    *,
    subject: str,
    prompt: str,
    can_seal_state: bool,
    choice: Choice | None = None,
) -> Confirmation | mcp_types.InputRequiredResult:
    """Ask *subject* to confirm *prompt* with a checkbox, or with *choice* when given; return their answer, or the input-required result a modern client must answer first.

    A decline, an unchecked box and an unpicked choice count as
    ``DECLINED``; a cancel, a missing response and a failed round trip count
    as ``UNANSWERED``. A failed round trip is logged at warning level: a
    client or transport fault worth seeing.
    """
    route = prompt_route(ctx, can_seal_state=can_seal_state)
    if route is PromptRoute.PLAIN:
        return Confirmation.UNSUPPORTED
    if route is PromptRoute.ELICIT:
        try:
            return await _elicit_answer(ctx, prompt, choice)
        except Exception as exc:  # noqa: BLE001 -- answered as no answer, logged
            logger.warning(
                "mcp.confirmation_elicit_failed",
                exc_type=type(exc).__name__,
                error=str(exc),
            )
            return Confirmation.UNANSWERED
    expected = _state(subject, prompt)
    responses = ctx.input_responses
    if ctx.request_state == expected and responses is not None:
        return _response_answer(responses.get(CONFIRM_REQUEST_KEY), choice)
    return mcp_types.InputRequiredResult(
        input_requests={
            CONFIRM_REQUEST_KEY: mcp_types.ElicitRequest(
                params=mcp_types.ElicitRequestFormParams(
                    message=prompt,
                    requested_schema=(
                        _CONFIRM_SCHEMA if choice is None else choice.schema()
                    ),
                )
            )
        },
        request_state=expected,
    )
