"""Gateway authorization of ``resources/read`` and ``prompts/get`` (issue #600).

The broker gates a read of a backend's resource, resource template or prompt
the way it gates a ``tools/call``: ``AuthorizationMiddleware`` resolves the
owning service, requires the service's default permission
(``ServiceRegistry.required_permission_for_component``), and writes one audit
record whatever the outcome. The record never carries the URI, which for a
templated resource holds argument values.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import mcp.types as mt
import pytest
import structlog.testing
from broker_state_helpers import authorization_middleware
from fastmcp.exceptions import AuthorizationError, ResourceError
from fastmcp.prompts.base import InputRequiredPromptResult
from fastmcp.resources.base import InputRequiredResourceResult
from mcp_middleware_authorization_support import (  # noqa: F401
    _CallNextRecorder,
    _FakeFastMCPContext,
    _FakeMiddlewareContext,
    captured_audits_fixture,
    policy_fixture,
)
from prometheus_client import REGISTRY

from af_mcp_broker.authorization import DISABLED_PERMISSION
from af_mcp_broker.constants import BUILTIN_SERVICE_NAME
from af_mcp_broker.lint_observations import LintObservationStore
from af_mcp_broker.mcp.middleware.authorization_mw import COMPONENT_OWNERS_STATE
from af_mcp_broker.service_registry import ServiceRegistry, ServiceSpec
from af_mcp_broker.shared_state import InMemorySharedState

# A templated read carries its argument values in the URI; none of this may
# reach the audit record.
_SECRET_URI = "toy://toy/item/secret-value-42"


def _service(name: str, required_permission: Any, **extra: Any) -> ServiceSpec:
    return ServiceSpec(
        name=name,
        prefix=name,
        url=f"http://{name}.invalid/mcp",
        transport="http",
        required_permission=required_permission,
        **extra,
    )


@pytest.fixture(name="registry")
def registry_fixture() -> ServiceRegistry:
    reg = ServiceRegistry()
    reg.register(_service("toy", "read_data"))
    reg.register(_service("open", "__none__"))
    reg.register(_service("credentialed", None))
    reg.register(
        _service(
            "condor",
            {"__default__": "manage_jobs", "query_jobs": "read_monitoring"},
        )
    )
    reg.register(_service("strict", {"query_jobs": "read_monitoring"}))
    reg.register(
        _service(
            "split",
            {
                "__default__": "manage_jobs",
                "__resource__": "read_data",
                "query_jobs": "read_monitoring",
            },
        )
    )
    reg.register(_service("promptonly", {"__prompt__": "read_data"}))
    reg.register(_service("plain", "read_data", auth_type="none"))
    return reg


class _FakeComponent:
    """A resolved component; only a template's ``uri_template`` is read."""

    uri_template = "toy://item/{name}"


class _FakeServer:
    """Resolves components the way the aggregator's providers do: each backend that serves the name or URI adds its service name to the request's owner set.

    A table value is the list of owning services; an empty list is a
    component the server's own local provider serves (no backend records
    itself), and a missing key resolves to nothing.
    """

    def __init__(
        self,
        ctx: _FakeFastMCPContext,
        *,
        resources: dict[str, list[str]] | None = None,
        templates: dict[str, list[str]] | None = None,
        prompts: dict[str, list[str]] | None = None,
    ) -> None:
        self._ctx = ctx
        self._resources = resources or {}
        self._templates = templates or {}
        self._prompts = prompts or {}

    async def _resolve(self, table: dict[str, list[str]], key: str) -> object | None:
        owners = table.get(key)
        if owners is None:
            return None
        recorded = await self._ctx.get_state(COMPONENT_OWNERS_STATE)
        recorded.update(owners)
        return _FakeComponent()

    async def get_resource(self, uri: str, version: Any = None) -> object | None:
        return await self._resolve(self._resources, uri)

    async def get_resource_template(
        self, uri: str, version: Any = None
    ) -> object | None:
        return await self._resolve(self._templates, uri)

    async def get_prompt(self, name: str, version: Any = None) -> object | None:
        return await self._resolve(self._prompts, name)


def _context(message: Any, principal: Any, **tables: Any) -> _FakeMiddlewareContext:
    ctx = _FakeFastMCPContext({"principal": principal})
    ctx.fastmcp = _FakeServer(ctx, **tables)  # type: ignore[attr-defined]
    return _FakeMiddlewareContext(message, ctx)


def _read(uri: str, principal: Any, **tables: Any) -> _FakeMiddlewareContext:
    return _context(mt.ReadResourceRequestParams(uri=uri), principal, **tables)


def _get_prompt(
    name: str, principal: Any, arguments: dict[str, str] | None = None, **tables: Any
) -> _FakeMiddlewareContext:
    return _context(
        mt.GetPromptRequestParams(name=name, arguments=arguments), principal, **tables
    )


def _input_required() -> mt.InputRequiredResult:
    return mt.InputRequiredResult(
        input_requests={
            "confirm": mt.ElicitRequest(
                params=mt.ElicitRequestFormParams(
                    message="Go ahead?",
                    requested_schema={"type": "object", "properties": {}},
                )
            )
        },
        request_state="backend-state",
    )


def _sample(name: str, labels: dict[str, str]) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.mark.parametrize("kind", ["resource", "prompt"])
@pytest.mark.parametrize(
    ("service", "expected"),
    [
        ("toy", "read_data"),
        ("open", "__none__"),
        ("credentialed", None),
        ("condor", "manage_jobs"),
        ("strict", DISABLED_PERMISSION),
    ],
)
def test_component_permission_is_the_service_default(
    registry: ServiceRegistry, service: str, expected: str | None, kind: str
) -> None:
    spec = registry.get(service)
    assert spec is not None
    assert registry.required_permission_for_component(spec, kind) == expected


@pytest.mark.parametrize(
    ("required_permission", "resource", "prompt"),
    [
        # Each key overrides __default__ for its own kind only.
        (
            {"__default__": "manage_jobs", "__resource__": "read_data"},
            "read_data",
            "manage_jobs",
        ),
        (
            {"__default__": "manage_jobs", "__prompt__": "read_data"},
            "manage_jobs",
            "read_data",
        ),
        # Without __default__, a kind with no key of its own is closed.
        ({"__prompt__": "read_data"}, DISABLED_PERMISSION, "read_data"),
        ({"__resource__": "__none__"}, "__none__", DISABLED_PERMISSION),
        # Per-tool keys still never apply.
        (
            {"resource": "read_data", "prompt": "read_data"},
            DISABLED_PERMISSION,
            DISABLED_PERMISSION,
        ),
    ],
)
def test_resource_and_prompt_keys_take_precedence_over_default(
    required_permission: dict[str, str], resource: str, prompt: str
) -> None:
    reg = ServiceRegistry()
    spec = _service("svc", required_permission)
    reg.register(spec)

    assert reg.required_permission_for_component(spec, "resource") == resource
    assert reg.required_permission_for_component(spec, "prompt") == prompt


def test_resource_and_prompt_keys_are_not_tool_names() -> None:
    """__resource__ and __prompt__ gate components only: no tool gets their permission, and the drift lint never reports them as stale tool keys."""
    reg = ServiceRegistry()
    spec = _service(
        "svc",
        {
            "__default__": "manage_jobs",
            "__resource__": "read_data",
            "__prompt__": "read_monitoring",
            "query_jobs": "read_monitoring",
        },
    )
    reg.register(spec)

    assert reg.mapped_tool_names(spec) == {"svc_query_jobs"}
    for name in ("svc___resource__", "svc___prompt__", "svc_other"):
        assert reg.required_permission_for(name, spec) == "manage_jobs"


def test_component_permission_ignores_a_tool_key_of_the_same_name(
    registry: ServiceRegistry,
) -> None:
    """A prompt or resource that shares a mapped tool's name does not inherit that tool's permission."""
    spec = registry.get("condor")
    assert spec is not None
    assert registry.required_permission_for("condor_query_jobs", spec) == (
        "read_monitoring"
    )
    assert registry.required_permission_for_component(spec, "prompt") == "manage_jobs"


async def test_entitled_read_proceeds_and_audits_success_without_the_uri(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    principal = make_principal(groups=["atlas"])
    context = _read(_SECRET_URI, principal, templates={_SECRET_URI: ["toy"]})
    call_next = _CallNextRecorder(result="contents")

    result = await mw.on_read_resource(context, call_next)

    assert result == "contents"
    assert call_next.called is True
    assert len(captured_audits) == 1
    record = captured_audits[0]
    assert record.outcome == "success"
    assert record.action == "resources/read"
    assert record.action_type == "read"
    assert record.permission == "read_data"
    assert record.target == "toy"
    assert record.mcp_service == "toy"
    assert record.args_summary == ""
    assert record.subject == principal.subject
    assert "secret-value-42" not in repr(dataclasses.asdict(record))
    # The client factory mints the caller's own credential for this service,
    # as it does for an authorized tools/call.
    assert await context.fastmcp_context.get_state("authorized_call_target") == "toy"


async def test_unentitled_read_is_denied_before_the_backend_and_audited(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    context = _read(
        _SECRET_URI, make_principal(groups=[]), resources={_SECRET_URI: ["toy"]}
    )
    call_next = _CallNextRecorder(result="contents")

    with pytest.raises(AuthorizationError) as excinfo:
        await mw.on_read_resource(context, call_next)

    message = str(excinfo.value)
    assert message.startswith(
        "Authorization denied: target 'toy' requires permission 'read_data'. "
        "Granted by membership in: atlas."
    )
    assert captured_audits[0].audit_id in message
    assert call_next.called is False
    assert await context.fastmcp_context.get_state("authorized_call_target") is None
    (record,) = captured_audits
    assert record.outcome == "denied"
    assert record.action == "resources/read"
    assert record.permission == "read_data"
    assert record.mcp_service == "toy"
    assert "secret-value-42" not in repr(dataclasses.asdict(record))


@pytest.mark.parametrize(
    ("service", "groups", "allowed"),
    [
        # Dict form: the default permission decides, not any per-tool one.
        ("condor", ["atlas"], False),
        ("condor", ["af-admins"], True),
        # Dict form without __default__: nobody reads its components.
        ("strict", ["atlas", "af-admins"], False),
        # auth_type: none gets the same check.
        ("plain", [], False),
        ("plain", ["atlas"], True),
        ("open", [], True),
        # Omitted required_permission: the credential layer is the gate.
        ("credentialed", [], True),
    ],
)
async def test_read_requires_the_service_default_permission(
    registry, policy, make_principal, captured_audits, service, groups, allowed
) -> None:
    mw = authorization_middleware(registry, policy)
    uri = f"{service}://thing"
    context = _read(uri, make_principal(groups=groups), resources={uri: [service]})
    call_next = _CallNextRecorder(result="contents")

    if allowed:
        await mw.on_read_resource(context, call_next)
    else:
        with pytest.raises(AuthorizationError, match="Authorization denied"):
            await mw.on_read_resource(context, call_next)

    assert call_next.called is allowed
    assert [r.outcome for r in captured_audits] == ["success" if allowed else "denied"]
    assert captured_audits[0].mcp_service == service


async def test_template_read_resolves_its_owner_through_the_template(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    context = _read(
        _SECRET_URI, make_principal(groups=[]), templates={_SECRET_URI: ["toy"]}
    )

    with pytest.raises(AuthorizationError):
        await mw.on_read_resource(context, _CallNextRecorder())

    assert captured_audits[0].target == "toy"


async def test_builtin_component_is_open_and_audited_as_the_gateway(
    registry, policy, make_principal, captured_audits
) -> None:
    """A component no backend owns is the gateway's own; it answers any authenticated caller, like the af_* tools."""
    mw = authorization_middleware(registry, policy)
    context = _read(
        "af://guide", make_principal(groups=[]), resources={"af://guide": []}
    )
    call_next = _CallNextRecorder(result="contents")

    await mw.on_read_resource(context, call_next)

    assert call_next.called is True
    (record,) = captured_audits
    assert record.outcome == "success"
    assert record.target == BUILTIN_SERVICE_NAME
    assert record.permission == "__none__"
    # Nothing to mint for the gateway's own components.
    assert await context.fastmcp_context.get_state("authorized_call_target") is None


async def test_uri_served_by_two_services_is_denied_as_ambiguous(
    registry, policy, make_principal, captured_audits
) -> None:
    lint_store = LintObservationStore(InMemorySharedState())
    mw = authorization_middleware(registry, policy, lint_store=lint_store)
    context = _read(
        "shared://doc",
        make_principal(groups=["atlas", "af-admins"]),
        resources={"shared://doc": ["toy", "open"]},
    )
    call_next = _CallNextRecorder(result="contents")

    with (
        structlog.testing.capture_logs() as logs,
        pytest.raises(AuthorizationError, match="more than one service"),
    ):
        await mw.on_read_resource(context, call_next)

    assert call_next.called is False
    (record,) = captured_audits
    assert record.outcome == "denied"
    assert record.mcp_service is None
    ambiguous = [e for e in logs if e["event"] == "mcp.component_owner_ambiguous"]
    assert len(ambiguous) == 1
    assert ambiguous[0]["log_level"] == "warning"
    assert ambiguous[0]["services"] == ["open", "toy"]
    assert ambiguous[0]["method"] == "resources/read"
    assert "shared://doc" not in repr(ambiguous[0])
    # Admins see it without reading logs (GET /v1/admin/tool-mapping-drift).
    [conflict] = await lint_store.component_conflicts()
    assert (conflict.method, conflict.component, conflict.services) == (
        "resources/read",
        "shared://doc",
        ("open", "toy"),
    )


@pytest.mark.parametrize(
    ("message", "tables", "component"),
    [
        # A template is named by its URI template, never by the requested
        # URI, which carries the caller's argument values.
        (
            mt.ReadResourceRequestParams(uri=_SECRET_URI),
            {"templates": {_SECRET_URI: ["toy", "open"]}},
            "toy://item/{name}",
        ),
        (
            mt.GetPromptRequestParams(name="summarize", arguments={"x": "secret"}),
            {"prompts": {"summarize": ["toy", "open"]}},
            "summarize",
        ),
    ],
    ids=["template", "prompt"],
)
async def test_an_ambiguous_component_is_recorded_for_admins_without_arguments(
    registry, policy, make_principal, captured_audits, message, tables, component
) -> None:
    lint_store = LintObservationStore(InMemorySharedState())
    mw = authorization_middleware(registry, policy, lint_store=lint_store)
    context = _context(message, make_principal(groups=["atlas"]), **tables)
    handler = (
        mw.on_read_resource
        if isinstance(message, mt.ReadResourceRequestParams)
        else mw.on_get_prompt
    )

    with pytest.raises(AuthorizationError, match="more than one service"):
        await handler(context, _CallNextRecorder())

    [conflict] = await lint_store.component_conflicts()
    assert conflict.component == component
    assert conflict.services == ("open", "toy")
    assert "secret" not in repr(conflict)


async def test_a_single_owner_read_records_no_conflict(
    registry, policy, make_principal, captured_audits
) -> None:
    lint_store = LintObservationStore(InMemorySharedState())
    mw = authorization_middleware(registry, policy, lint_store=lint_store)

    await mw.on_read_resource(
        _read(
            "toy://a", make_principal(groups=["atlas"]), resources={"toy://a": ["toy"]}
        ),
        _CallNextRecorder(result="ok"),
    )

    assert await lint_store.component_conflicts() == []


async def test_unresolved_uri_falls_through_to_not_found_unaudited(
    registry, policy, make_principal, captured_audits
) -> None:
    """Nothing serves the URI (or the caller's listing of its service was skipped): fastmcp's own lookup answers not found, unaudited."""
    mw = authorization_middleware(registry, policy)
    context = _read("nowhere://x", make_principal(groups=[]))
    call_next = _CallNextRecorder(result="not found downstream")

    await mw.on_read_resource(context, call_next)

    assert call_next.called is True
    assert captured_audits == []


async def test_backend_error_is_audited_and_reraised(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    context = _read(
        _SECRET_URI, make_principal(groups=["atlas"]), resources={_SECRET_URI: ["toy"]}
    )

    with pytest.raises(ResourceError, match="backend down"):
        await mw.on_read_resource(
            context, _CallNextRecorder(error=ResourceError("backend down"))
        )

    (record,) = captured_audits
    assert record.outcome == "error"
    assert record.error == "backend down"
    assert record.error_class == "backend_error"
    assert record.duration_ms is not None


async def test_entitled_prompt_get_audits_argument_keys_only(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    context = _get_prompt(
        "toy_summarize",
        make_principal(groups=["atlas"]),
        arguments={"dataset": "data18_13TeV.secret"},
        prompts={"toy_summarize": ["toy"]},
    )
    call_next = _CallNextRecorder(result="rendered")

    assert await mw.on_get_prompt(context, call_next) == "rendered"

    (record,) = captured_audits
    assert record.outcome == "success"
    assert record.action == "prompts/get"
    assert record.args_summary == "dataset=..."
    assert record.mcp_service == "toy"
    assert "data18_13TeV.secret" not in repr(dataclasses.asdict(record))


async def test_unentitled_prompt_get_is_denied(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    context = _get_prompt(
        "toy_summarize", make_principal(groups=[]), prompts={"toy_summarize": ["toy"]}
    )
    call_next = _CallNextRecorder(result="rendered")

    with pytest.raises(AuthorizationError, match="requires permission 'read_data'"):
        await mw.on_get_prompt(context, call_next)

    assert call_next.called is False
    assert [r.outcome for r in captured_audits] == ["denied"]
    assert captured_audits[0].action == "prompts/get"


async def test_component_reads_are_counted_by_service_method_and_outcome(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)

    def count(method: str, outcome: str) -> float:
        return _sample(
            "af_mcp_component_reads_total",
            {"service": "toy", "method": method, "outcome": outcome},
        )

    before = {
        key: count(*key)
        for key in (("resources/read", "success"), ("prompts/get", "denied"))
    }

    await mw.on_read_resource(
        _read(
            _SECRET_URI,
            make_principal(groups=["atlas"]),
            resources={_SECRET_URI: ["toy"]},
        ),
        _CallNextRecorder(result="contents"),
    )
    with pytest.raises(AuthorizationError):
        await mw.on_get_prompt(
            _get_prompt("toy_p", make_principal(groups=[]), prompts={"toy_p": ["toy"]}),
            _CallNextRecorder(),
        )

    assert (
        count("resources/read", "success") == before[("resources/read", "success")] + 1
    )
    assert count("prompts/get", "denied") == before[("prompts/get", "denied")] + 1


async def test_no_principal_fails_closed(registry, policy, captured_audits) -> None:
    mw = authorization_middleware(registry, policy)
    context = _read(_SECRET_URI, None, resources={_SECRET_URI: ["toy"]})
    call_next = _CallNextRecorder()

    with pytest.raises(AuthorizationError):
        await mw.on_read_resource(context, call_next)

    assert call_next.called is False
    assert captured_audits == []


@pytest.mark.parametrize(
    ("method", "result"),
    [
        ("resources/read", InputRequiredResourceResult(_input_required())),
        ("prompts/get", InputRequiredPromptResult(_input_required())),
    ],
)
async def test_a_component_asking_for_input_is_audited_as_input_required(
    registry, policy, make_principal, captured_audits, method, result
) -> None:
    """A backend that answers a read with an input request has not returned content yet: the leg is audited as input_required and not counted as a success, as for a tool (#619)."""
    mw = authorization_middleware(registry, policy)
    principal = make_principal(groups=["atlas"])
    if method == "resources/read":
        context = _read(_SECRET_URI, principal, resources={_SECRET_URI: ["toy"]})
        handler = mw.on_read_resource
    else:
        context = _get_prompt("toy_p", principal, prompts={"toy_p": ["toy"]})
        handler = mw.on_get_prompt

    def count(outcome: str) -> float:
        return _sample(
            "af_mcp_component_reads_total",
            {"service": "toy", "method": method, "outcome": outcome},
        )

    before = {o: count(o) for o in ("success", "input_required")}

    assert await handler(context, _CallNextRecorder(result=result)) is result

    (record,) = captured_audits
    assert record.outcome == "input_required"
    assert record.action == method
    assert record.error is None
    assert record.duration_ms is not None
    assert record.result_bytes is None
    assert count("input_required") == before["input_required"] + 1
    assert count("success") == before["success"]


@pytest.mark.parametrize(
    ("method", "groups", "allowed"),
    [
        # "split" gates resources on __resource__ (read_data, held by atlas)
        # and prompts on __default__ (manage_jobs, held by af-admins).
        ("resources/read", ["atlas"], True),
        ("resources/read", ["af-admins"], False),
        ("prompts/get", ["atlas"], False),
        ("prompts/get", ["af-admins"], True),
    ],
)
async def test_resource_key_gates_reads_and_default_gates_prompts(
    registry, policy, make_principal, captured_audits, method, groups, allowed
) -> None:
    mw = authorization_middleware(registry, policy)
    principal = make_principal(groups=groups)
    if method == "resources/read":
        context = _read("split://doc", principal, resources={"split://doc": ["split"]})
        handler = mw.on_read_resource
    else:
        context = _get_prompt("split_p", principal, prompts={"split_p": ["split"]})
        handler = mw.on_get_prompt
    call_next = _CallNextRecorder(result="ok")

    if allowed:
        await handler(context, call_next)
    else:
        with pytest.raises(AuthorizationError, match="Authorization denied"):
            await handler(context, call_next)

    assert call_next.called is allowed
    (record,) = captured_audits
    assert record.permission == (
        "read_data" if method == "resources/read" else "manage_jobs"
    )


async def test_prompt_key_without_default_closes_resources(
    registry, policy, make_principal, captured_audits
) -> None:
    mw = authorization_middleware(registry, policy)
    principal = make_principal(groups=["atlas", "af-admins"])

    await mw.on_get_prompt(
        _get_prompt("po_p", principal, prompts={"po_p": ["promptonly"]}),
        _CallNextRecorder(result="ok"),
    )
    with pytest.raises(AuthorizationError, match="has no permission mapping"):
        await mw.on_read_resource(
            _read("po://doc", principal, resources={"po://doc": ["promptonly"]}),
            _CallNextRecorder(result="ok"),
        )

    assert [r.outcome for r in captured_audits] == ["success", "denied"]
