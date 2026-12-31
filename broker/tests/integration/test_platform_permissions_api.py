"""Tests for the platform permissions that gate the ``/v1/admin/*`` routes.

``ADMIN_ROUTE_PERMISSIONS`` is the one table from route to required
permission; these tests enumerate it against the booted app's routes and
drive each route with a caller holding exactly one permission.
"""

from __future__ import annotations

import pytest

from af_mcp_broker.api.auth import ADMIN_ROUTE_PERMISSIONS
from af_mcp_broker.app import app as broker_app
from af_mcp_broker.authorization import (
    ADMIN_PERMISSION,
    PLATFORM_PERMISSIONS,
    EntitlementPolicy,
)

# Paths below the /v1 prefix, as ADMIN_ROUTE_PERMISSIONS keys them. The
# OpenAPI document is the one place the nested routers' full paths are listed.
_V1 = "/v1"
_ADMIN_ROUTES = sorted(
    (method.upper(), path.removeprefix(_V1))
    for path, operations in broker_app.openapi()["paths"].items()
    if path.startswith(f"{_V1}/admin")
    for method in operations
)

# GET /v1/admin/maintenance answers every caller and only shows an admin more.
_PUBLIC_ROUTE = ("GET", "/admin/maintenance")

# One group per permission, so a caller's groups pick exactly what it holds.
_POLICY = EntitlementPolicy(
    group_permissions={
        **{
            permission: [permission]
            for permission in (ADMIN_PERMISSION, *PLATFORM_PERMISSIONS)
        },
    }
)

_REQUEST_KWARGS = {
    ("POST", "/admin/maintenance"): {"json": {"enabled": False}},
}


def _call(client, method: str, path: str):
    kwargs = _REQUEST_KWARGS.get((method, path), {})
    return client.request(
        method,
        _V1
        + path.replace("{lookup_id}", "tok-unknown").replace(
            "{client_id}", "https%3A%2F%2Fclient.example%2Fmeta.json"
        ),
        params={"subject": "sub-x"},
        **kwargs,
    )


@pytest.fixture
def platform_client(app_client, make_principal):
    client, state = app_client
    # In place: the usage and token services hold the policy object the app
    # booted with, so replacing the broker state's field would not reach them.
    client.app.state.broker.entitlement_policy.group_permissions.update(
        _POLICY.group_permissions
    )

    def as_holder(*groups: str) -> None:
        state["principal"] = make_principal(groups=list(groups))

    return client, as_holder


def test_there_are_admin_routes_to_check() -> None:
    assert _ADMIN_ROUTES


def test_every_admin_route_is_in_the_table() -> None:
    assert set(_ADMIN_ROUTES) == set(ADMIN_ROUTE_PERMISSIONS)


def test_the_table_names_only_admin_or_platform_permissions() -> None:
    assert set(ADMIN_ROUTE_PERMISSIONS.values()) <= {
        ADMIN_PERMISSION,
        *PLATFORM_PERMISSIONS,
    }


def test_every_platform_permission_gates_at_least_one_route() -> None:
    assert set(ADMIN_ROUTE_PERMISSIONS.values()) >= PLATFORM_PERMISSIONS


@pytest.mark.parametrize(("method", "path"), _ADMIN_ROUTES)
def test_the_mapped_permission_opens_the_route(platform_client, method, path) -> None:
    client, as_holder = platform_client
    as_holder(ADMIN_ROUTE_PERMISSIONS[method, path])

    assert _call(client, method, path).status_code != 403


@pytest.mark.parametrize(
    ("method", "path"), [r for r in _ADMIN_ROUTES if r != _PUBLIC_ROUTE]
)
def test_every_other_platform_permission_does_not(
    platform_client, method, path
) -> None:
    client, as_holder = platform_client
    required = ADMIN_ROUTE_PERMISSIONS[method, path]
    as_holder(*(PLATFORM_PERMISSIONS - {required}))

    assert _call(client, method, path).status_code == 403


@pytest.mark.parametrize(
    ("method", "path"), [r for r in _ADMIN_ROUTES if r != _PUBLIC_ROUTE]
)
def test_admin_opens_no_route(platform_client, method, path) -> None:
    client, as_holder = platform_client
    as_holder(ADMIN_PERMISSION)

    assert _call(client, method, path).status_code == 403


def test_a_usage_reader_gets_the_summary_but_cannot_toggle_maintenance(
    platform_client,
) -> None:
    client, as_holder = platform_client
    as_holder("platform:usage:read")

    assert client.get("/v1/admin/usage/summary").status_code == 200
    toggled = client.post("/v1/admin/maintenance", json={"enabled": True})
    assert toggled.status_code == 403
    assert "platform:maintenance:write" in toggled.json()["detail"]


def test_naming_another_subjects_usage_needs_the_usage_permission(
    platform_client,
) -> None:
    client, as_holder = platform_client
    as_holder("platform:users:read")

    assert client.get("/v1/usage", params={"subject": "sub-x"}).status_code == 403
    as_holder("platform:usage:read")
    assert client.get("/v1/usage", params={"subject": "sub-x"}).status_code == 200


def test_a_maintenance_writer_is_still_blocked_by_maintenance_mode(
    platform_client,
) -> None:
    client, as_holder = platform_client
    as_holder("platform:maintenance:write")

    toggled = client.post("/v1/admin/maintenance", json={"enabled": True})
    assert toggled.status_code == 200
    # The bypass is the admin permission alone.
    assert client.get("/v1/identities").status_code == 503
    # The admin router stays reachable, so the holder can switch it off again.
    assert (
        client.post("/v1/admin/maintenance", json={"enabled": False}).status_code == 200
    )
    assert client.get("/v1/identities").status_code == 200
