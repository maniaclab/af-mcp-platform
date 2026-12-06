"""Assemble a caller's usage summary.

The single implementation behind both ``GET /v1/usage`` (``api/usage.py``)
and the ``af_usage`` MCP tool (``mcp/diagnostics.py``), both reached through
``UsageService`` (``service.py``): store query and aggregation shaping live
here so the two surfaces can never drift apart. The response models are in
``views.py``.

Honesty caveats (``TOKEN_ESTIMATE_CAVEAT``, repeated in both surfaces'
descriptions): the token numbers are an ESTIMATE of what each tool result
would inject into an LLM client's context -- not provider-reported usage,
and not the user's full token volume (their prompts, the model's own
output, and every non-tool token are invisible to the broker). Image tokens
follow Anthropic's documented 28 px-patch rule on an assumed
high-resolution tier (``audit/image_tokens.py``).
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from af_mcp_broker.audit.image_tokens import ASSUMED_TIER
from af_mcp_broker.usage.store import add_content
from af_mcp_broker.usage.views import (
    UsageByContentType,
    UsageByDay,
    UsageByService,
    UsageResponse,
    UsageTotals,
)

if TYPE_CHECKING:
    from datetime import date

    from af_mcp_broker.audit.measure import ContentMeasure
    from af_mcp_broker.usage.store import UsageAggregate, UsageStore

# The single statement of how token numbers are estimated, shared by the
# /v1/usage route description and the af_usage tool description; it mirrors
# docs/observability.md ("How token counts are estimated"), and
# tests/unit/test_token_explainer_docs.py fails if it drifts from the code.
TOKEN_ESTIMATE_CAVEAT = (
    "Token counts are ESTIMATES of what tool results add to the LLM client's "
    "context -- not provider-reported usage, and not the user's full token "
    "volume. Text is counted with tiktoken o200k_base; images with Claude's "
    f"vision rule (28x28 px patches, high-resolution tier: {ASSUMED_TIER.max_edge} "
    f"px long edge, at most {ASSUMED_TIER.max_tokens} tokens per image); audio, "
    "blobs and resource links record bytes only. `by_content_type` splits the "
    "totals per content type and may sum to less than the totals for calls "
    "recorded before the breakdown existed."
)

# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------


async def build_usage_summary(
    store: UsageStore,
    subject: str,
    days: int,
) -> UsageResponse:
    """Return *subject*'s usage over the trailing *days*-day window."""
    aggregates: list[UsageAggregate] = await store.query(subject, days)

    totals = UsageTotals(
        calls=sum(a.calls for a in aggregates),
        errors=sum(a.calls for a in aggregates if a.outcome == "error"),
        duration_ms=sum(a.duration_ms for a in aggregates),
        result_bytes=sum(a.result_bytes for a in aggregates),
        result_tokens_est=sum(a.result_tokens_est for a in aggregates),
    )

    # Roll the (day, service, method, outcome) aggregates up along each axis.
    by_service_acc: dict[str, dict[str, int]] = defaultdict(
        lambda: {"calls": 0, "errors": 0, "result_bytes": 0, "result_tokens_est": 0}
    )
    by_day_acc: dict[date, dict[str, int]] = defaultdict(
        lambda: {"calls": 0, "result_tokens_est": 0}
    )
    by_content_acc: dict[str, ContentMeasure] = {}
    for a in aggregates:
        for content_type, measure in a.content.items():
            by_content_acc[content_type] = add_content(
                by_content_acc.get(content_type), measure
            )
        svc = by_service_acc[a.service]
        svc["calls"] += a.calls
        svc["errors"] += a.calls if a.outcome == "error" else 0
        svc["result_bytes"] += a.result_bytes
        svc["result_tokens_est"] += a.result_tokens_est
        day = by_day_acc[a.day]
        day["calls"] += a.calls
        day["result_tokens_est"] += a.result_tokens_est

    return UsageResponse(
        subject=subject,
        window_days=days,
        totals=totals,
        by_service=[
            UsageByService(service=service, **acc)
            for service, acc in sorted(by_service_acc.items())
        ],
        by_day=[UsageByDay(date=day, **acc) for day, acc in sorted(by_day_acc.items())],
        by_content_type=[
            UsageByContentType(
                content_type=content_type,
                blocks=m.blocks,
                bytes=m.bytes,
                tokens_est=m.tokens_est,
            )
            for content_type, m in sorted(by_content_acc.items())
        ],
    )
