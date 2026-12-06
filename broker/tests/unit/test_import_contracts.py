"""Tests that the "/v1 route modules are independent" import-linter contract covers every route module.

The contract in ``broker/pyproject.toml`` lists the route modules by name, so
a new module under ``af_mcp_broker/api/`` would otherwise go unchecked until
someone remembered to add it. Every module there is either in the contract
or one of the named non-route modules below.
"""

from __future__ import annotations

import pkgutil
import tomllib
from pathlib import Path

import af_mcp_broker.api

_PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"
_CONTRACT_NAME = "/v1 route modules are independent"

# api/ modules that are not route modules, so routes may import them: the
# auth dependencies, the HTTPException subclasses, the maintenance
# dependency, and the router aggregator (imported only by app).
_NOT_ROUTE_MODULES = frozenset({"auth", "errors", "maintenance_gate", "router"})


def _contract_modules() -> set[str]:
    with _PYPROJECT.open("rb") as fh:
        contracts = tomllib.load(fh)["tool"]["importlinter"]["contracts"]
    [contract] = [c for c in contracts if c["name"] == _CONTRACT_NAME]
    return set(contract["modules"])


def _api_modules() -> set[str]:
    return {
        info.name
        for info in pkgutil.iter_modules(af_mcp_broker.api.__path__)
        if info.name != "__init__"
    }


def test_every_api_module_is_in_the_route_contract_or_named_as_not_a_route() -> None:
    listed = _contract_modules()
    uncovered = sorted(
        name
        for name in _api_modules() - _NOT_ROUTE_MODULES
        if f"af_mcp_broker.api.{name}" not in listed
    )

    assert not uncovered, (
        f"af_mcp_broker.api modules {uncovered} are in neither the "
        f"{_CONTRACT_NAME!r} contract in broker/pyproject.toml nor this "
        "test's _NOT_ROUTE_MODULES: add a route module to the contract's "
        "`modules`, or a module that defines no routes to _NOT_ROUTE_MODULES."
    )


def test_the_route_contract_lists_only_existing_route_modules() -> None:
    existing = {f"af_mcp_broker.api.{name}" for name in _api_modules()}
    not_routes = {f"af_mcp_broker.api.{name}" for name in _NOT_ROUTE_MODULES}

    listed = _contract_modules()

    assert listed <= existing, f"unknown modules listed: {sorted(listed - existing)}"
    assert not listed & not_routes, (
        f"non-route modules listed in the contract: {sorted(listed & not_routes)}"
    )
