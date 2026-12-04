"""Tests for service_status.service_status's use of a recorded tools/list failure."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from af_mcp_broker.credentials import CredentialRegistry
from af_mcp_broker.service_registry import ServiceRegistry, ServiceSpec
from af_mcp_broker.service_status import STATUS_DETAILS, service_status

if TYPE_CHECKING:
    from collections.abc import Callable


def _spec() -> ServiceSpec:
    return ServiceSpec(
        name="example",
        prefix="example",
        url="http://example.invalid/mcp",
        transport="http",
        required_permission="__none__",
        auth_type="none",
    )


@pytest.mark.parametrize("reason", ["unavailable", "timeout"])
async def test_recorded_backend_failure_shows_unavailable_to_every_caller(
    reason: str, make_principal: Callable[..., Any]
) -> None:
    """The catalog has one status for a backend that did not answer: a
    recorded "timeout" (issue #589) reads as "unavailable" there, like a
    recorded "unavailable", for every caller."""
    spec = _spec()
    registry = ServiceRegistry()
    registry.register(spec)
    registry.record_list_failure(spec.name, reason, "alice")

    status, detail, request_id, link_state = await service_status(
        spec,
        make_principal(subject="bob"),
        set(),
        CredentialRegistry(),
        registry,
    )

    assert status == "unavailable"
    assert detail == STATUS_DETAILS["unavailable"]
    assert request_id is None
    assert link_state is None
