"""Usage response models, shared by ``GET /v1/usage`` and the ``af_usage`` MCP tool.

``summary.py`` builds them from the store's aggregates; ``service.py``
returns them to both surfaces.
"""

from __future__ import annotations

# Runtime import (not TYPE_CHECKING): pydantic must resolve UsageByDay.date's
# annotation when the model class is built.
from datetime import date  # noqa: TC003

from pydantic import BaseModel, ConfigDict


class UsageTotals(BaseModel):
    model_config = ConfigDict(frozen=True)

    calls: int
    errors: int
    duration_ms: float
    result_bytes: int
    result_tokens_est: int


class UsageByService(BaseModel):
    model_config = ConfigDict(frozen=True)

    service: str
    calls: int
    errors: int
    result_bytes: int
    result_tokens_est: int


class UsageByDay(BaseModel):
    model_config = ConfigDict(frozen=True)

    date: date
    calls: int
    result_tokens_est: int


class UsageByContentType(BaseModel):
    """One MCP content type's share of the window's tool results.

    ``content_type`` is an open set (``text``, ``image``, ``audio``,
    ``resource``, ``resource_link``, ``structured``, and whatever MCP adds).
    Calls recorded without a breakdown appear in ``totals`` but in no entry
    here, so the entries can sum to less than ``totals``.
    """

    model_config = ConfigDict(frozen=True)

    content_type: str
    blocks: int
    bytes: int
    tokens_est: int


class UsageResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    subject: str
    window_days: int
    totals: UsageTotals
    by_service: list[UsageByService]
    by_day: list[UsageByDay]
    by_content_type: list[UsageByContentType]
