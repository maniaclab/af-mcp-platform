"""Tests for api.auth.require_permission -- the single-permission dependency on /v1."""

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


@pytest.fixture
def probe(make_principal):
    app = FastAPI()
    app.add_exception_handler(IdentityError, _identity_error_handler)
    app.state.broker = make_broker_state(
        entitlement_policy=EntitlementPolicy(
            group_permissions={
                "triage": ["manage_feedback"],
                "helpers": ["manage_feedback", "read_data"],
                "__authenticated__": ["report_feedback"],
            }
        )
    )

    @app.get("/probe")
    async def _probe(
        principal: Annotated[Principal, Depends(require_permission("manage_feedback"))],
    ) -> dict:
        return {"subject": principal.subject}

    state = {"principal": make_principal(groups=["atlas"])}
    app.dependency_overrides[keycloak_dependency] = lambda: state["principal"]
    with TestClient(app) as client:
        yield client, state
    app.dependency_overrides.clear()


def test_a_holder_of_the_permission_is_allowed(probe, make_principal) -> None:
    client, state = probe
    state["principal"] = make_principal(groups=["triage"])

    resp = client.get("/probe")

    assert resp.status_code == 200
    assert resp.json() == {"subject": state["principal"].subject}


def test_a_caller_without_it_is_403_naming_the_granting_groups(probe) -> None:
    client, _state = probe

    resp = client.get("/probe")

    assert resp.status_code == 403
    assert resp.json()["detail"] == (
        "This action requires the manage_feedback permission. "
        "Granted by membership in: helpers, triage."
    )


def test_a_permission_from_authenticated_counts(make_principal) -> None:
    """__authenticated__ grants reach every caller, as on /mcp."""
    app = FastAPI()
    app.add_exception_handler(IdentityError, _identity_error_handler)
    app.state.broker = make_broker_state(
        entitlement_policy=EntitlementPolicy(
            group_permissions={"__authenticated__": ["report_feedback"]}
        )
    )

    @app.get("/probe")
    async def _probe(
        principal: Annotated[Principal, Depends(require_permission("report_feedback"))],
    ) -> dict:
        return {"subject": principal.subject}

    app.dependency_overrides[keycloak_dependency] = lambda: make_principal(groups=[])
    with TestClient(app) as client:
        assert client.get("/probe").status_code == 200
