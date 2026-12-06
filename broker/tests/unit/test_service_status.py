"""Tests for service_status.service_status's use of a recorded tools/list failure."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx2
import pytest

from af_mcp_broker.config import SUPPORT_CONTACT_FALLBACK, Settings
from af_mcp_broker.credentials import CredentialCache, CredentialRegistry
from af_mcp_broker.credentials.oidc import OIDCProvider
from af_mcp_broker.service_registry import ServiceRegistry, ServiceSpec
from af_mcp_broker.service_status import (
    SESSION_REQUIRED_LINK_DETAIL,
    STATUS_DETAILS,
    holds_any_required_permission,
    service_status,
)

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
        support_contact=SUPPORT_CONTACT_FALLBACK,
    )

    assert status == "unavailable"
    assert detail == STATUS_DETAILS["unavailable"]
    assert request_id is None
    assert link_state is None


def _mixed_spec(required_permission: dict[str, str]) -> ServiceSpec:
    return ServiceSpec(
        name="example",
        prefix="example",
        url="http://example.invalid/mcp",
        transport="http",
        required_permission=required_permission,
        auth_type="none",
    )


# A per-tool map that opens some tools to everyone ("__none__", as a
# tool's own entry or as "__default__") and gates others behind a real
# permission.
MIXED_PERMISSION_MAPS = [
    pytest.param(
        {"__default__": "__none__", "admin_tool": "manage_jobs"}, id="default-open"
    ),
    pytest.param(
        {"open_tool": "__none__", "admin_tool": "manage_jobs"}, id="tool-open"
    ),
]


@pytest.mark.parametrize("required_permission", MIXED_PERMISSION_MAPS)
def test_open_tool_makes_service_reachable_without_the_gated_permission(
    required_permission: dict[str, str],
) -> None:
    """A caller who holds none of a service's real permissions can still
    call its "__none__" tools, so the service is reachable for them."""
    assert holds_any_required_permission(_mixed_spec(required_permission), set())


@pytest.mark.parametrize("required_permission", MIXED_PERMISSION_MAPS)
async def test_open_tool_service_is_available_to_caller_without_gated_permission(
    required_permission: dict[str, str], make_principal: Callable[..., Any]
) -> None:
    """/v1/catalog reports such a service "available", not
    "permission_required", to a caller lacking the gated permission."""
    spec = _mixed_spec(required_permission)
    registry = ServiceRegistry()
    registry.register(spec)

    status, _, request_id, _ = await service_status(
        spec,
        make_principal(subject="bob"),
        set(),
        CredentialRegistry(),
        registry,
        support_contact=SUPPORT_CONTACT_FALLBACK,
    )

    assert status == "available"
    assert request_id is None


def _keycloak_brokered(requests: list[httpx2.Request]) -> OIDCProvider:
    """An OIDCProvider whose Keycloak records every request and answers "linked"."""

    def _handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200)

    return OIDCProvider(
        settings=Settings(oidc_issuer="https://keycloak.test/realms/connect"),
        cache=CredentialCache(),
        alias="atlas-oidc",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(_handle)),
    )


async def test_pat_caller_sees_session_required_for_a_keycloak_brokered_service(
    make_principal: Callable[..., Any],
) -> None:
    """A PAT caller is told the link cannot be checked with a PAT, never "not linked", and Keycloak is not asked (issue #601)."""
    spec = ServiceSpec(
        name="rucio",
        prefix="rucio",
        url="http://rucio.invalid/mcp",
        transport="http",
        required_permission="__none__",
        auth_type="bearer",
    )
    registry = ServiceRegistry()
    registry.register(spec)
    requests: list[httpx2.Request] = []
    credential_registry = CredentialRegistry()
    credential_registry.register("rucio", _keycloak_brokered(requests))

    status, detail, request_id, link_state = await service_status(
        spec,
        make_principal(token_id="lookup-1"),
        set(),
        credential_registry,
        registry,
        support_contact=SUPPORT_CONTACT_FALLBACK,
    )

    assert (status, detail, request_id, link_state) == (
        "link_required",
        SESSION_REQUIRED_LINK_DETAIL,
        None,
        "session_required",
    )
    assert requests == []


def test_fully_gated_map_still_needs_one_of_its_permissions() -> None:
    """Without a "__none__" entry, a caller holding none of the map's
    permissions cannot reach the service; holding one is enough."""
    spec = _mixed_spec({"read_tool": "read_monitoring", "admin_tool": "manage_jobs"})

    assert not holds_any_required_permission(spec, set())
    assert holds_any_required_permission(spec, {"read_monitoring"})
