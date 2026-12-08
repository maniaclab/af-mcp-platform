"""GET /v1/usage -- self-service usage accounting.

Serves the calling user their own tool-call usage -- the subject comes from
the authenticated principal by default, never a parameter, unless the caller
holds ``platform:usage:read``, in which case ``?subject=`` overrides which
subject's usage is returned -- aggregated by the
UsageStore (``usage/``).

Honesty caveats (also in the route's OpenAPI description): the token
numbers are an ESTIMATE of what each tool result would inject into an LLM
client's context (``TOKEN_ESTIMATE_CAVEAT``) -- not provider-reported
usage, and not the user's full token volume (their prompts, the model's own
output, and every non-tool token are invisible to the broker).

The rule on who may read which subject's usage lives in ``UsageService``
(``usage/service.py``), the response models in ``usage/views.py``, and the
assembly (store query and aggregation shaping) in ``usage/summary.py``, all
shared with the ``af_usage`` MCP tool; this route is a thin HTTP wrapper over
the service.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from af_mcp_broker.api.auth import keycloak_dependency
from af_mcp_broker.broker_state import get_broker_state
from af_mcp_broker.principal import Principal
from af_mcp_broker.usage import MAX_USAGE_WINDOW_DAYS
from af_mcp_broker.usage.summary import TOKEN_ESTIMATE_CAVEAT
from af_mcp_broker.usage.views import UsageResponse

router = APIRouter(prefix="/usage", tags=["usage"])


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get(
    "",
    response_model=UsageResponse,
    summary="Get the caller's own usage, or (admins) another subject's",
    description=(
        "Per-service, per-day and per-content-type aggregates of the caller's "
        "tool calls over a trailing window. "
        f"{TOKEN_ESTIMATE_CAVEAT} A caller "
        "with the platform:usage:read permission may pass ``subject`` to view another "
        "subject's usage instead of their own; anyone else passing it is "
        "rejected."
    ),
)
async def get_usage(
    request: Request,
    principal: Annotated[Principal, Depends(keycloak_dependency)],
    days: Annotated[int, Query(ge=1, le=MAX_USAGE_WINDOW_DAYS)] = 30,
    subject: Annotated[
        str | None,
        Query(
            description=(
                "View this subject's usage instead of the caller's own. "
                "Requires the platform:usage:read permission."
            )
        ),
    ] = None,
) -> UsageResponse:
    """Return the caller's own usage, or the chosen subject's for a ``platform:usage:read`` holder.

    Scoped strictly to ``principal.subject`` unless a holder of ``platform:usage:read`` passes
    ``subject=`` to view another user's usage.

    Token counts are ESTIMATES of tool-result context injection only (see
    the module docstring's honesty caveats).
    """
    # An unprivileged caller's `subject` is refused inside the service; the app maps
    # its UsageForbiddenError onto the 403 every missing permission gets.
    return await get_broker_state(request).usage.summary(principal, subject, days)
