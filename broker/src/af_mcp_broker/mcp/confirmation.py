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
"""

from __future__ import annotations

import enum
import hashlib
from typing import TYPE_CHECKING, Any

import mcp_types
import structlog
from fastmcp.server.elicitation import AcceptedElicitation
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


class _ConfirmForm(BaseModel):
    """The handshake-era form: the same single field as ``_CONFIRM_SCHEMA``."""

    confirm: bool = Field(
        title="Confirm",
        description="Check to go ahead; leave unchecked to cancel.",
    )


class Confirmation(enum.Enum):
    """The user's answer, or that the client cannot be asked."""

    CONFIRMED = "confirmed"
    DECLINED = "declined"
    UNSUPPORTED = "unsupported"


def _state(subject: str, prompt: str) -> str:
    digest = hashlib.sha256(f"{subject}\0{prompt}".encode()).hexdigest()
    return f"{_STATE_PREFIX}{digest}"


def _accepted(response: object) -> bool:
    return (
        isinstance(response, mcp_types.ElicitResult)
        and response.action == "accept"
        and isinstance(response.content, dict)
        and response.content.get(_CONFIRM_FIELD) is True
    )


async def confirm_action(
    ctx: Context, *, subject: str, prompt: str, can_seal_state: bool
) -> Confirmation | mcp_types.InputRequiredResult:
    """Ask *subject* to confirm *prompt*; return their answer, or the input-required result a modern client must answer first.

    A decline, a cancel, an unchecked box and a failed round trip all count
    as ``DECLINED``. A failed round trip is logged at warning level: a client
    or transport fault worth seeing.
    """
    route = prompt_route(ctx, can_seal_state=can_seal_state)
    if route is PromptRoute.PLAIN:
        return Confirmation.UNSUPPORTED
    if route is PromptRoute.ELICIT:
        try:
            result = await ctx.elicit(prompt, response_type=_ConfirmForm)
        except Exception as exc:  # noqa: BLE001 -- answered as a decline, logged
            logger.warning(
                "mcp.confirmation_elicit_failed",
                exc_type=type(exc).__name__,
                error=str(exc),
            )
            return Confirmation.DECLINED
        if isinstance(result, AcceptedElicitation) and result.data.confirm is True:
            return Confirmation.CONFIRMED
        return Confirmation.DECLINED
    expected = _state(subject, prompt)
    responses = ctx.input_responses
    if ctx.request_state == expected and responses is not None:
        if _accepted(responses.get(CONFIRM_REQUEST_KEY)):
            return Confirmation.CONFIRMED
        return Confirmation.DECLINED
    return mcp_types.InputRequiredResult(
        input_requests={
            CONFIRM_REQUEST_KEY: mcp_types.ElicitRequest(
                params=mcp_types.ElicitRequestFormParams(
                    message=prompt, requested_schema=_CONFIRM_SCHEMA
                )
            )
        },
        request_state=expected,
    )
