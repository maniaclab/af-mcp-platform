"""Tests for api.auth.require_permission applied to the admin permission."""

from __future__ import annotations

from typing import Annotated

import pytest
from broker_state_helpers import make_broker_state
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from af_mcp_broker.api.auth import keycloak_dependency, require_permission
from af_mcp_broker.app import _identity_error_handler
from af_mcp_broker.authorization import EntitlementPolicy
from af_mcp_broker.identity import IdentityError
from af_mcp_broker.principal import Principal

require_admin = require_permission("admin")


@pytest.fixture
def admin_test_app(make_principal):
    app = FastAPI()
    app.add_exception_handler(IdentityError, _identity_error_handler)
    app.state.broker = make_broker_state(
        entitlement_policy=EntitlementPolicy(
            group_permissions={"af-admins": ["admin"], "atlas": ["read_data"]}
        )
    )

    @app.get("/probe")
    async def probe(principal: Annotated[Principal, Depends(require_admin)]) -> dict:
        return {"subject": principal.subject}

    state = {"principal": make_principal(groups=["atlas"])}
    app.dependency_overrides[keycloak_dependency] = lambda: state["principal"]
    with TestClient(app) as client:
        yield client, state
    app.dependency_overrides.clear()


def test_a_holder_of_the_admin_permission_is_allowed(admin_test_app, make_principal):
    client, state = admin_test_app
    state["principal"] = make_principal(groups=["atlas", "af-admins"])
    resp = client.get("/probe")
    assert resp.status_code == 200
    assert resp.json() == {"subject": state["principal"].subject}


def test_a_caller_without_it_is_403_with_the_groups_that_grant_it(admin_test_app):
    client, _state = admin_test_app
    resp = client.get("/probe")
    assert resp.status_code == 403
    assert resp.json()["detail"] == (
        "This action requires the admin permission. "
        "Granted by membership in: af-admins."
    )


def test_an_admins_pat_narrowed_without_admin_is_403(admin_test_app, make_principal):
    client, state = admin_test_app
    state["principal"] = make_principal(
        groups=["af-admins"], permission_grant=frozenset({"read_data"})
    )
    resp = client.get("/probe")
    assert resp.status_code == 403
