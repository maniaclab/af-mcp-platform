"""Tests for the admin API -- POST/GET /v1/admin/maintenance."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import structlog
from broker_state_helpers import set_broker_state
from conftest import make_claims
from fastmcp.server.providers.proxy import ProxyTool
from mcp.types import Tool as McpTool

from af_mcp_broker import identity
from af_mcp_broker.api import admin
from af_mcp_broker.authorization import EntitlementPolicy
from af_mcp_broker.maintenance import (
    MaintenanceModeStore,
    MaintenanceState,
    MaintenanceStateConflictError,
)
from af_mcp_broker.maintenance.store import InMemoryMaintenanceModeStore
from af_mcp_broker.mcp import aggregator
from af_mcp_broker.mcp.middleware import entitlement_mw
from af_mcp_broker.mcp.middleware.entitlement_mw import EntitlementMiddleware
from af_mcp_broker.service_registry import (
    AnnotationMismatch,
    ServiceSpec,
    ToolMappingDrift,
)


@pytest.fixture
def maintenance_client(app_client_factory, monkeypatch):
    with app_client_factory() as (client, state):
        set_broker_state(
            client.app, maintenance_mode_store=InMemoryMaintenanceModeStore()
        )
        yield client, state


_ENABLED_BY_ADMIN = MaintenanceState(
    enabled=True, reason="upgrading", enabled_by="admin-sub", enabled_at=1.0
)


@pytest.fixture
def bearer_for(maintenance_client, sig_key, static_principal_cache, monkeypatch):
    """Return a callable minting a real, validatable bearer header for a subject.

    GET /v1/admin/maintenance validates its optional bearer itself (it has no
    keycloak_dependency to override), so these tests drive the real JWT
    path: the app's JWKS cache holds *sig_key*, and the subject's groups come
    from the static directory, as in production. The directory resolves
    ``admin-sub`` (the enabler in ``_ENABLED_BY_ADMIN``) to ``gstark``.
    """
    client, _state = maintenance_client
    settings = client.app.state.broker.settings
    monkeypatch.setitem(
        identity._jwks_cache,
        settings.oidc_jwks_uri,
        identity._JwksEntry(keys=[sig_key.jwk], fetched_at=time.monotonic()),
    )
    cache, directory = static_principal_cache
    directory.groups_by_subject["admin-sub"] = ["af-admins"]
    directory.posix_by_subject["admin-sub"] = {"unixname": "gstark"}
    set_broker_state(client.app, principal_cache=cache)

    def _bearer(subject: str, groups: list[str]) -> dict[str, str]:
        directory.groups_by_subject[subject] = groups
        token = sig_key.sign(
            make_claims(
                sub=subject, iss=settings.oidc_issuer, aud=settings.oidc_audience
            )
        )
        return {"Authorization": f"Bearer {token}"}

    return _bearer, directory


def _enable_as_admin(client) -> None:
    asyncio.run(client.app.state.broker.maintenance_mode_store.set(_ENABLED_BY_ADMIN))


def _assert_public_fields_only(body: dict) -> None:
    assert body["enabled"] is True
    assert body["reason"] == "upgrading"
    assert body["enabled_at"] == 1.0
    assert body["enabled_by"] is None
    assert body["enabled_by_unixname"] is None
    assert body["enabled_by_email"] is None
    assert body["enabled_by_display_name"] is None


def test_get_status_hides_the_enabling_admin_from_an_anonymous_caller(
    maintenance_client,
):
    client, _state = maintenance_client
    client.app.dependency_overrides.clear()  # a genuinely unauthenticated caller
    _enable_as_admin(client)

    resp = client.get("/v1/admin/maintenance")

    assert resp.status_code == 200
    _assert_public_fields_only(resp.json())


def test_get_status_hides_the_enabling_admin_behind_an_invalid_bearer(
    maintenance_client, bearer_for
):
    """A bad bearer must not turn the banner's route into a 401."""
    client, _state = maintenance_client
    client.app.dependency_overrides.clear()
    _enable_as_admin(client)

    resp = client.get(
        "/v1/admin/maintenance", headers={"Authorization": "Bearer not-a-jwt"}
    )

    assert resp.status_code == 200
    _assert_public_fields_only(resp.json())


def test_get_status_hides_the_enabling_admin_from_a_non_admin(
    maintenance_client, bearer_for
):
    """A valid non-admin bearer is neither refused nor shown who enabled it."""
    client, _state = maintenance_client
    client.app.dependency_overrides.clear()
    bearer, _directory = bearer_for
    _enable_as_admin(client)

    resp = client.get("/v1/admin/maintenance", headers=bearer("user-1", ["atlas"]))

    assert resp.status_code == 200
    _assert_public_fields_only(resp.json())


def test_get_status_shows_the_enabling_admin_to_an_admin(
    maintenance_client, bearer_for
):
    client, _state = maintenance_client
    client.app.dependency_overrides.clear()
    bearer, directory = bearer_for
    directory.display_names_by_subject["admin-sub"] = "Ada Admin"
    _enable_as_admin(client)

    resp = client.get(
        "/v1/admin/maintenance", headers=bearer("other-admin", ["af-admins"])
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["enabled"] is True
    assert body["reason"] == "upgrading"
    assert body["enabled_at"] == 1.0
    assert body["enabled_by"] == "admin-sub"
    assert body["enabled_by_unixname"] == "gstark"
    assert body["enabled_by_email"] == ""
    assert body["enabled_by_display_name"] == "Ada Admin"


def test_get_status_requires_no_auth_at_all(maintenance_client):
    client, _state = maintenance_client
    client.app.dependency_overrides.clear()  # simulate a genuinely unauthenticated caller
    resp = client.get("/v1/admin/maintenance")
    assert resp.status_code == 200
    assert resp.json()["enabled"] is False


def test_post_requires_the_maintenance_permission(maintenance_client):
    client, _state = maintenance_client
    resp = client.post("/v1/admin/maintenance", json={"enabled": True, "reason": "r"})
    assert resp.status_code == 403
    assert (
        resp.json()["detail"]
        == "This action requires the platform:maintenance:write permission. Granted by membership in: af-admins."
    )
    # The refused request left maintenance mode off.
    assert client.get("/v1/admin/maintenance").json()["enabled"] is False


def test_admin_can_enable_and_it_shows_up_on_get(
    maintenance_client, make_principal, bearer_for
):
    client, state = maintenance_client
    bearer, _directory = bearer_for
    state["principal"] = make_principal(groups=["af-admins"], subject="admin-sub")

    resp = client.post(
        "/v1/admin/maintenance", json={"enabled": True, "reason": "upgrading"}
    )
    assert resp.status_code == 200

    status_resp = client.get(
        "/v1/admin/maintenance", headers=bearer("admin-sub", ["af-admins"])
    )
    body = status_resp.json()
    assert body["enabled"] is True
    assert body["reason"] == "upgrading"
    assert body["enabled_by"] == "admin-sub"
    assert body["enabled_at"] is not None


def test_enabled_by_resolves_to_unixname_when_principal_cache_can(
    maintenance_client, make_principal, bearer_for
):
    client, state = maintenance_client
    bearer, _directory = bearer_for
    state["principal"] = make_principal(groups=["af-admins"], subject="admin-sub")

    post_resp = client.post(
        "/v1/admin/maintenance", json={"enabled": True, "reason": "upgrading"}
    )
    assert post_resp.json()["enabled_by_unixname"] == "gstark"

    get_resp = client.get(
        "/v1/admin/maintenance", headers=bearer("admin-sub", ["af-admins"])
    )
    body = get_resp.json()
    assert body["enabled_by"] == "admin-sub"
    assert body["enabled_by_unixname"] == "gstark"


def test_enabled_by_falls_back_to_bare_subject_when_unresolvable(
    maintenance_client, make_principal, bearer_for
):
    client, state = maintenance_client
    bearer, directory = bearer_for
    directory.unavailable_subjects.add("admin-sub")
    state["principal"] = make_principal(groups=["af-admins"], subject="admin-sub")

    client.post("/v1/admin/maintenance", json={"enabled": True, "reason": "upgrading"})

    # A different admin reads it: the enabler's own subject is unresolvable.
    resp = client.get(
        "/v1/admin/maintenance", headers=bearer("other-admin", ["af-admins"])
    )
    body = resp.json()
    assert body["enabled_by"] == "admin-sub"
    assert body["enabled_by_unixname"] is None
    assert body["enabled_by_email"] == ""


def test_enabled_by_resolution_fields_are_null_when_disabled(maintenance_client):
    client, _state = maintenance_client
    resp = client.get("/v1/admin/maintenance")
    body = resp.json()
    assert body["enabled_by"] is None
    assert body["enabled_by_unixname"] is None
    assert body["enabled_by_email"] is None


def test_admin_can_disable_and_enabled_by_at_are_cleared(
    maintenance_client, make_principal
):
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins"], subject="admin-sub")
    client.post("/v1/admin/maintenance", json={"enabled": True, "reason": "upgrading"})

    resp = client.post("/v1/admin/maintenance", json={"enabled": False})
    assert resp.status_code == 200
    body = resp.json()
    assert body["enabled"] is False
    assert body["reason"] is None
    assert body["enabled_by"] is None
    assert body["enabled_at"] is None


@pytest.mark.parametrize(
    ("enabled", "action"),
    [(True, "maintenance_enable"), (False, "maintenance_disable")],
)
def test_toggle_is_audited_and_logged(
    maintenance_client, make_principal, monkeypatch, enabled, action
):
    """An admin state change leaves an audit record (who, enabled/disabled,
    the reason the admin gave) and an info log line."""
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins"], subject="admin-sub")
    # A throwaway logger for the same reason as _lint_events's: the booted
    # app's cache_logger_on_first_use would otherwise pin the module logger.
    monkeypatch.setattr(admin, "logger", structlog.get_logger(admin.__name__))

    with structlog.testing.capture_logs() as logs:
        resp = client.post(
            "/v1/admin/maintenance", json={"enabled": enabled, "reason": "upgrading"}
        )

    assert resp.status_code == 200
    (audit,) = [e for e in logs if e["event"] == "audit"]
    assert audit["subject"] == "admin-sub"
    assert audit["action"] == action
    assert audit["action_type"] == "state_change"
    assert audit["outcome"] == "success"
    assert "upgrading" in audit["args_summary"]
    (info,) = [e for e in logs if e["event"] == "maintenance.mode_changed"]
    assert info["log_level"] == "info"
    assert info["subject"] == "admin-sub"
    assert info["enabled"] is enabled
    assert info["reason"] == "upgrading"


def test_conflicting_toggle_is_not_audited(maintenance_client, make_principal):
    """A toggle that lost the compare-and-set race changed nothing, so it
    must not be audited as a change."""
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins"], subject="admin-sub")

    class _ConflictingStore(InMemoryMaintenanceModeStore):
        async def set(self, new_state: MaintenanceState) -> None:
            raise MaintenanceStateConflictError

    set_broker_state(client.app, maintenance_mode_store=_ConflictingStore())

    with structlog.testing.capture_logs() as logs:
        resp = client.post(
            "/v1/admin/maintenance", json={"enabled": True, "reason": "r"}
        )

    assert resp.status_code == 409
    assert [e for e in logs if e["event"] == "audit"] == []


def test_disable_clears_reason_too(maintenance_client, make_principal):
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins"], subject="admin-sub")
    client.post("/v1/admin/maintenance", json={"enabled": True, "reason": "upgrading"})

    # A reason passed alongside enabled=False must not persist -- otherwise
    # it would linger, unauthenticated, until the next POST overwrites it.
    resp = client.post(
        "/v1/admin/maintenance", json={"enabled": False, "reason": "ignored"}
    )
    assert resp.status_code == 200
    assert resp.json()["reason"] is None


def test_disable_persists_and_is_readable_back_via_get(
    maintenance_client, make_principal
):
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins"], subject="admin-sub")
    client.post("/v1/admin/maintenance", json={"enabled": True, "reason": "upgrading"})

    disable_resp = client.post("/v1/admin/maintenance", json={"enabled": False})
    assert disable_resp.status_code == 200

    status_resp = client.get("/v1/admin/maintenance")
    assert status_resp.status_code == 200
    body = status_resp.json()
    assert body["enabled"] is False
    assert body["reason"] is None
    assert body["enabled_by"] is None
    assert body["enabled_at"] is None


class _ConflictingStore(MaintenanceModeStore):
    """Stub store whose set() always loses the compare-and-set race, to verify the endpoint translates MaintenanceStateConflictError into a client-actionable response rather than a bare 500."""

    async def start(self) -> None:
        pass

    async def get(self) -> MaintenanceState:
        return MaintenanceState(
            enabled=False, reason=None, enabled_by=None, enabled_at=None
        )

    async def set(self, state: MaintenanceState) -> None:
        raise MaintenanceStateConflictError("simulated concurrent writer")


def test_post_conflict_from_store_returns_409(maintenance_client, make_principal):
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins"], subject="admin-sub")
    set_broker_state(client.app, maintenance_mode_store=_ConflictingStore())

    resp = client.post("/v1/admin/maintenance", json={"enabled": True, "reason": "r"})
    assert resp.status_code == 409
    assert "retry" in resp.json()["detail"].lower()


class _BrokenGetStore(MaintenanceModeStore):
    """Stub store whose get() always raises, simulating a Vault/Postgres outage -- verifies GET fails open (200, disabled) rather than 500ing."""

    async def start(self) -> None:
        pass

    async def get(self) -> MaintenanceState:
        raise RuntimeError("simulated store outage")

    async def set(self, state: MaintenanceState) -> None:
        raise AssertionError("not exercised by this test")


def test_get_fails_open_when_store_is_unreachable(maintenance_client):
    client, _state = maintenance_client
    client.app.dependency_overrides.clear()  # GET requires no auth at all
    set_broker_state(client.app, maintenance_mode_store=_BrokenGetStore())

    resp = client.get("/v1/admin/maintenance")
    assert resp.status_code == 200
    body = resp.json()
    assert body["enabled"] is False
    assert body["reason"] is None
    assert body["enabled_at"] is None
    assert body["enabled_by"] is None
    assert body["enabled_by_email"] is None


def test_get_fails_open_for_an_admin_when_store_is_unreachable(
    maintenance_client, bearer_for
):
    client, _state = maintenance_client
    client.app.dependency_overrides.clear()
    bearer, _directory = bearer_for
    set_broker_state(client.app, maintenance_mode_store=_BrokenGetStore())

    resp = client.get(
        "/v1/admin/maintenance", headers=bearer("other-admin", ["af-admins"])
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["enabled"] is False
    assert body["enabled_by"] is None
    assert body["enabled_by_unixname"] is None
    assert body["enabled_by_email"] == ""


# ---------------------------------------------------------------------------
# GET /v1/admin/annotation-mismatches (issue #238 B.8) and
# GET /v1/admin/tool-mapping-drift (issue #330). Both read the shared
# LintObservationStore (issue #332), so the page shows the same thing from
# whichever replica answers, and says when each service was last observed.
# ---------------------------------------------------------------------------

_MISMATCH = AnnotationMismatch(
    service="rucio",
    tool="rucio_list_dids",
    declared_read_only_hint=False,
    resolved_action_type="read",
    resolved_via="permission",
    permission="read_data",
)
_DRIFT = ToolMappingDrift(
    service="rucio",
    prefix="rucio",
    advertised=2,
    routable=2,
    unmapped=("rucio_submit_job",),
    stale=("rucio_old_tool",),
    unroutable=(),
)


def _observe(client, service, mismatches=(), drift=None):
    store = client.app.state.broker.lint_observations
    asyncio.run(store.observe(service, mismatches, drift))


def _service_status(body, service):
    return next(s for s in body["services"] if s["service"] == service)


@pytest.mark.parametrize("path", ["annotation-mismatches", "tool-mapping-drift"])
def test_lint_tables_require_admin(maintenance_client, path):
    client, _state = maintenance_client  # default principal has no admin group
    resp = client.get(f"/v1/admin/{path}")
    assert resp.status_code == 403
    assert (
        resp.json()["detail"]
        == "This action requires the platform:diagnostics:read permission. Granted by membership in: af-admins."
    )


@pytest.mark.parametrize(
    ("path", "findings_key"),
    [("annotation-mismatches", "mismatches"), ("tool-mapping-drift", "drift")],
)
def test_nothing_observed_yet_is_reported_per_service_not_as_clean(
    maintenance_client, make_principal, path, findings_key
):
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins"])

    resp = client.get(f"/v1/admin/{path}")

    assert resp.status_code == 200
    body = resp.json()
    assert body[findings_key] == []
    assert body["retention_seconds"] > 0
    services = {s["service"]: s["last_observed"] for s in body["services"]}
    assert services  # every configured service is listed...
    assert set(services.values()) == {None}  # ...and none is claimed observed


def test_the_builtin_gateway_service_is_not_listed(maintenance_client, make_principal):
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins"])

    body = client.get("/v1/admin/annotation-mismatches").json()

    builtin = {
        s.name
        for s in client.app.state.broker.service_registry.all_services()
        if s.builtin
    }
    assert builtin
    assert not builtin & {s["service"] for s in body["services"]}


def test_annotation_mismatches_come_from_the_shared_observation(
    maintenance_client, make_principal
):
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins"])
    _observe(client, "rucio", mismatches=(_MISMATCH,))

    body = client.get("/v1/admin/annotation-mismatches").json()

    assert body["mismatches"] == [
        {
            "service": "rucio",
            "tool": "rucio_list_dids",
            "declared_read_only_hint": False,
            "resolved_action_type": "read",
            "resolved_via": "permission",
            "permission": "read_data",
        }
    ]
    assert _service_status(body, "rucio")["last_observed"] is not None
    assert _service_status(body, "ami")["last_observed"] is None


def test_an_observed_clean_service_has_a_timestamp_and_no_findings(
    maintenance_client, make_principal
):
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins"])
    _observe(client, "rucio")

    body = client.get("/v1/admin/annotation-mismatches").json()

    assert body["mismatches"] == []
    assert _service_status(body, "rucio")["last_observed"] is not None


def test_what_the_registry_alone_recorded_is_not_reported(
    maintenance_client, make_principal
):
    """The in-process records only dedupe the log line and metric; the page reads the shared store."""
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins"])
    client.app.state.broker.service_registry.record_annotation_mismatch(_MISMATCH)

    assert client.get("/v1/admin/annotation-mismatches").json()["mismatches"] == []


def test_tool_mapping_drift_comes_from_the_shared_observation(
    maintenance_client, make_principal
):
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins"])
    _observe(client, "rucio", drift=_DRIFT)

    body = client.get("/v1/admin/tool-mapping-drift").json()

    assert body["drift"] == [
        {
            "service": "rucio",
            "prefix": "rucio",
            "advertised": 2,
            "routable": 2,
            "unmapped": ["rucio_submit_job"],
            "stale": ["rucio_old_tool"],
            "unroutable": [],
        }
    ]
    assert _service_status(body, "rucio")["last_observed"] is not None


def test_tool_mapping_drift_lists_every_exclusion_with_its_reason(
    maintenance_client, make_principal
):
    """issue #575: exclusions are config, so they are listed without any observation."""
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins"])
    client.app.state.broker.service_registry.register(
        ServiceSpec(
            name="excluding",
            prefix="excl",
            url="http://excluding.invalid/mcp",
            transport="http",
            required_permission="__none__",
            auth_type="none",
            exclude_tools={
                "zap": "Deletes <everything>; use excl_list.",
                "advertise": "Infrastructure only.",
            },
        )
    )

    body = client.get("/v1/admin/tool-mapping-drift").json()

    assert [e for e in body["excluded_tools"] if e["service"] == "excluding"] == [
        {
            "service": "excluding",
            "tool": "excl_advertise",
            "reason": "Infrastructure only.",
        },
        {
            "service": "excluding",
            "tool": "excl_zap",
            "reason": "Deletes <everything>; use excl_list.",
        },
    ]
    assert body["drift"] == []


# ---------------------------------------------------------------------------
# A backend renamed its tools away from an apply_namespace: false service's
# prefix (atlas-search-mcp-bridge's atlas_opensearch_* -> aos_*, twice in
# production). Driven through the real provider and middleware rather than
# by seeding registry state, so the test fails if either stops recording.
# ---------------------------------------------------------------------------

_AOS_TOOLS = ("aos_aggregate", "aos_describe", "aos_inspect", "aos_query", "aos_search")
_OLD_AOS_KEYS = (
    "atlas_opensearch_aggregate",
    "atlas_opensearch_describe",
    "atlas_opensearch_inspect",
    "atlas_opensearch_query",
    "atlas_opensearch_search",
)


def _list_renamed_backend(
    client, monkeypatch, advertised: tuple[str, ...]
) -> list[dict]:
    """Register the atlas_search_service config, then list its backend
    (advertising *advertised*) through its provider and EntitlementMiddleware.

    Returns the captured log events. Both modules' loggers are swapped for
    throwaway ones: the booted app configures structlog with
    cache_logger_on_first_use, so the real module loggers' first use here
    would pin them to this app boot's processor list, which the next boot
    replaces -- and capture_logs in every later test (test_mcp_aggregator.py)
    would then stop seeing their events.
    """
    monkeypatch.setattr(aggregator, "logger", structlog.get_logger(aggregator.__name__))
    monkeypatch.setattr(
        entitlement_mw, "logger", structlog.get_logger(entitlement_mw.__name__)
    )
    registry = client.app.state.broker.service_registry
    registry.register(
        ServiceSpec(
            name="atlas_search_service",
            prefix="atlas_opensearch",
            url="http://atlas-search.invalid/mcp",
            transport="http",
            required_permission=dict.fromkeys(_OLD_AOS_KEYS, "read_data"),
            # No credential needed, so nothing but routing can make this
            # service anything other than "available".
            auth_type="none",
            apply_namespace=False,
        )
    )
    upstream = [
        ProxyTool.from_mcp_tool(
            lambda: None, McpTool(name=name, input_schema={"type": "object"})
        )
        for name in advertised
    ]
    monkeypatch.setattr(
        aggregator.ProxyProvider, "_list_tools", AsyncMock(return_value=upstream)
    )

    async def _factory():
        raise AssertionError("ProxyProvider._list_tools is stubbed above")

    provider = aggregator._ObservableProxyProvider(
        "atlas_search_service",
        _factory,
        registry=registry,
        policy=EntitlementPolicy(),
        route_prefix="atlas_opensearch",
    )
    mw = EntitlementMiddleware(
        registry,
        client.app.state.broker.entitlement_policy,
        lint_store=client.app.state.broker.lint_observations,
    )

    async def _run() -> None:
        tools = await provider._list_tools()

        async def _call_next(_context):
            return tools

        # No fastmcp context: the lint still runs on the full listing, and
        # the (fail-closed) filtered result is irrelevant here.
        await mw.on_list_tools(SimpleNamespace(fastmcp_context=None), _call_next)

    with structlog.testing.capture_logs() as logs:
        asyncio.run(_run())
    return logs


def test_renamed_backend_is_drift_and_not_available(
    maintenance_client, make_principal, monkeypatch
):
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins", "atlas"])

    logs = _list_renamed_backend(client, monkeypatch, _AOS_TOOLS)

    mismatch_events = [
        e for e in logs if e["event"] == "aggregator.tool_prefix_mismatch"
    ]
    assert len(mismatch_events) == 1
    assert mismatch_events[0]["count"] == 5

    drift = {
        d["service"]: d
        for d in client.get("/v1/admin/tool-mapping-drift").json()["drift"]
    }
    assert drift["atlas_search_service"] == {
        "service": "atlas_search_service",
        "prefix": "atlas_opensearch",
        "advertised": 5,
        "routable": 0,
        "unmapped": [],
        "stale": list(_OLD_AOS_KEYS),
        "unroutable": list(_AOS_TOOLS),
    }

    servers = {s["name"]: s for s in client.get("/v1/catalog").json()["servers"]}
    service = servers["atlas_search_service"]
    assert service["status"] == "misconfigured"
    assert "5 advertised, 0 routable" in service["status_detail"]
    assert service["request_id"]


def test_matching_backend_has_no_drift_and_is_available(
    maintenance_client, make_principal, monkeypatch
):
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins", "atlas"])

    logs = _list_renamed_backend(client, monkeypatch, _OLD_AOS_KEYS)

    assert not [e for e in logs if e["event"] == "aggregator.tool_prefix_mismatch"]
    assert client.get("/v1/admin/tool-mapping-drift").json()["drift"] == []
    servers = {s["name"]: s for s in client.get("/v1/catalog").json()["servers"]}
    assert servers["atlas_search_service"]["status"] == "available"


# ---------------------------------------------------------------------------
# A resource URI or prompt name more than one service serves (issue #600):
# AuthorizationMiddleware refuses the read and records the conflict in the
# same shared store, and the drift report lists it.
# ---------------------------------------------------------------------------


def test_tool_mapping_drift_lists_no_component_conflict_when_none_is_recorded(
    maintenance_client, make_principal
):
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins"])

    body = client.get("/v1/admin/tool-mapping-drift").json()

    assert body["component_conflicts"] == []


def test_tool_mapping_drift_lists_recorded_component_conflicts(
    maintenance_client, make_principal
):
    client, state = maintenance_client
    state["principal"] = make_principal(groups=["af-admins"])
    store = client.app.state.broker.lint_observations
    asyncio.run(
        store.observe_component_conflict(
            "resources/read", "docs://guide", ["rucio", "ami"]
        )
    )

    body = client.get("/v1/admin/tool-mapping-drift").json()

    [conflict] = body["component_conflicts"]
    assert conflict["method"] == "resources/read"
    assert conflict["component"] == "docs://guide"
    assert conflict["services"] == ["ami", "rucio"]
    assert conflict["observed_at"] > 0
