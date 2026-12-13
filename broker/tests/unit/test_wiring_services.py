"""Unit tests for the service-catalog and identity-target builders (``wiring/services.py``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from conftest import SHIPPED_POLICY, TEST_SERVICES

from af_mcp_broker import shared_state
from af_mcp_broker.authorization import PLATFORM_PERMISSIONS
from af_mcp_broker.config import (
    KeycloakBrokeredProviderConfig,
    KrbTokenProviderConfig,
    ServiceXTokenProviderConfig,
    Settings,
    X509ProviderConfig,
)
from af_mcp_broker.service_registry import ServiceRegistry, service_list_failure_key
from af_mcp_broker.shared_state import InMemorySharedState
from af_mcp_broker.wiring.services import (
    IdentityTargets,
    build_identity_targets,
    build_service_catalog,
)

if TYPE_CHECKING:
    from pathlib import Path

    from af_mcp_broker.service_registry import ServiceSpec

_POLICY = "group_permissions:\n  atlas: [read_data]\n"


def _service(name: str, auth_type: str, permission: str = "read_data") -> str:
    return (
        f"  - name: {name}\n"
        f"    prefix: {name}\n"
        f"    url: http://{name}.invalid/mcp\n"
        f"    auth_type: {auth_type}\n"
        f"    required_permission: {permission}\n"
    )


def _settings(tmp_path: Path, services: str | None, **overrides: Any) -> Settings:
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(_POLICY)
    services_file = tmp_path / "services.yaml"
    if services is not None:
        services_file.write_text(
            f"services:\n{services}" if services else "services: []"
        )
    return Settings(
        oidc_issuer="https://kc.invalid/realms/x",
        policy_file=str(policy_file),
        services_file=str(services_file),
        vault_addr="https://vault.invalid",
        vault_kv_root="mcp",
        vault_auth_role="r",
        **overrides,
    )


def _specs(tmp_path: Path, services: str, **overrides: Any) -> list[ServiceSpec]:
    return build_service_catalog(_settings(tmp_path, services, **overrides)).services


class TestBuildServiceCatalog:
    def test_loads_operator_services_without_the_builtin_entry(
        self, tmp_path: Path
    ) -> None:
        catalog = build_service_catalog(
            _settings(tmp_path, _service("rucio", "bearer"))
        )

        assert [spec.name for spec in catalog.services] == ["rucio"]
        assert catalog.entitlement_policy.group_permissions == {"atlas": ["read_data"]}
        # The registry carries the builtin gateway service too; `services` does not.
        assert any(spec.builtin for spec in catalog.service_registry.all_services())

    async def test_service_wide_list_failures_go_to_the_shared_store_with_the_configured_ttl(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue #719: every replica and the daily report read a service's status from the shared store."""
        now = [1000.0]
        monkeypatch.setattr(shared_state.time, "monotonic", lambda: now[0])
        store = InMemorySharedState()
        catalog = build_service_catalog(
            _settings(
                tmp_path,
                _service("rucio", "bearer"),
                service_list_failure_ttl_seconds=120,
            ),
            shared_state=store,
        )

        await catalog.service_registry.record_list_failure("rucio", "timeout", None)

        assert await store.get(service_list_failure_key("rucio")) == "timeout"
        now[0] += 121
        assert await store.get(service_list_failure_key("rucio")) is None

    def test_the_shipped_dev_services_are_accepted(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, "")
        settings.services_file = str(TEST_SERVICES)
        settings.policy_file = str(SHIPPED_POLICY)

        catalog = build_service_catalog(settings)

        shipped = ServiceRegistry()
        shipped.load(str(TEST_SERVICES))
        assert [spec.name for spec in catalog.services] == [
            spec.name for spec in shipped.all_services() if not spec.builtin
        ]

    def test_refuses_a_missing_services_file(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, None)

        with pytest.raises(RuntimeError, match="SERVICES_FILE") as excinfo:
            build_service_catalog(settings)

        assert str(tmp_path / "services.yaml") in str(excinfo.value)

    def test_refuses_an_unreadable_services_file(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, None)
        (tmp_path / "services.yaml").mkdir()

        with pytest.raises(RuntimeError, match="SERVICES_FILE"):
            build_service_catalog(settings)

    @pytest.mark.parametrize(
        "services_text",
        ["services: [unclosed\n", "services:\n  - prefix: rucio\n"],
        ids=["malformed-yaml", "entry-without-name-and-url"],
    )
    def test_refuses_an_invalid_services_file(
        self, tmp_path: Path, services_text: str
    ) -> None:
        settings = _settings(tmp_path, None)
        (tmp_path / "services.yaml").write_text(services_text)

        with pytest.raises(RuntimeError, match="SERVICES_FILE"):
            build_service_catalog(settings)

    @pytest.mark.parametrize(
        "services_text",
        ["", "services: []\n", "services:\n", "other: {}\n"],
        ids=["empty-file", "empty-list", "null-list", "no-services-key"],
    )
    def test_refuses_a_services_file_that_defines_no_services(
        self, tmp_path: Path, services_text: str
    ) -> None:
        settings = _settings(tmp_path, None)
        (tmp_path / "services.yaml").write_text(services_text)

        with pytest.raises(RuntimeError, match="SERVICES_FILE") as excinfo:
            build_service_catalog(settings)

        assert str(tmp_path / "services.yaml") in str(excinfo.value)

    def test_the_shipped_dev_policy_is_accepted(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, _service("rucio", "bearer"))
        settings.policy_file = str(SHIPPED_POLICY)

        catalog = build_service_catalog(settings)

        assert "read_data" in catalog.entitlement_policy.group_permissions["atlas"]

    def test_refuses_a_missing_policy_file(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, "")
        (tmp_path / "policy.yaml").unlink()

        with pytest.raises(RuntimeError, match="POLICY_FILE") as excinfo:
            build_service_catalog(settings)

        assert str(tmp_path / "policy.yaml") in str(excinfo.value)

    def test_refuses_an_unreadable_policy_file(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, "")
        policy_path = tmp_path / "policy.yaml"
        policy_path.unlink()
        policy_path.mkdir()

        with pytest.raises(RuntimeError, match="POLICY_FILE"):
            build_service_catalog(settings)

    @pytest.mark.parametrize(
        "policy_text",
        [
            "",
            "group_permissions: {}\n",
            "target_action_types: {}\n",
            "group_permissions:\n  atlas: []\n  __authenticated__: []\n",
        ],
        ids=["empty-file", "empty-mapping", "no-mapping-key", "groups-grant-nothing"],
    )
    def test_refuses_a_policy_that_grants_nothing(
        self, tmp_path: Path, policy_text: str
    ) -> None:
        settings = _settings(tmp_path, "")
        (tmp_path / "policy.yaml").write_text(policy_text)

        with pytest.raises(RuntimeError, match="grants no permissions"):
            build_service_catalog(settings)

    def test_refuses_a_permission_that_is_not_declared(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, _service("rucio", "bearer", "no_such_perm"))

        with pytest.raises(RuntimeError, match="neither built-in nor declared"):
            build_service_catalog(settings)

    def test_refuses_a_permission_no_group_grants(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, _service("rucio", "bearer", "manage_jobs"))

        with pytest.raises(RuntimeError, match="no group in group_permissions grants"):
            build_service_catalog(settings)

    def test_refuses_an_unknown_platform_permission(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, _service("rucio", "bearer"))
        (tmp_path / "policy.yaml").write_text(
            "group_permissions:\n  atlas: [read_data]\n  ops: [platform:usage:reed]\n"
        )

        with pytest.raises(RuntimeError, match=r"platform:usage:reed"):
            build_service_catalog(settings)

    def test_accepts_every_known_platform_permission(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, _service("rucio", "bearer"))
        known = sorted(PLATFORM_PERMISSIONS)
        (tmp_path / "policy.yaml").write_text(
            f"group_permissions:\n  atlas: [read_data]\n  ops: {known}\n"
        )

        catalog = build_service_catalog(settings)

        assert catalog.entitlement_policy.group_permissions["ops"] == known

    @pytest.mark.parametrize("key", ["__default__", "__resource__", "__prompt__"])
    @pytest.mark.parametrize(
        ("permission", "error"),
        [
            ("no_such_perm", "neither built-in nor declared"),
            ("manage_jobs", "no group in group_permissions grants"),
        ],
        ids=["undeclared", "ungranted"],
    )
    def test_reserved_keys_of_a_permission_map_are_validated_alike(
        self, tmp_path: Path, key: str, permission: str, error: str
    ) -> None:
        """__resource__ and __prompt__ values are checked like __default__'s: declared, and granted by some group."""
        mapping = f"{{list_dids: read_data, {key}: {permission}}}"
        settings = _settings(tmp_path, _service("rucio", "bearer", mapping))

        with pytest.raises(RuntimeError, match=error):
            build_service_catalog(settings)

    def test_resource_and_prompt_keys_load_from_services_yaml(
        self, tmp_path: Path
    ) -> None:
        mapping = (
            "{__default__: read_data, __resource__: __none__, __prompt__: read_data}"
        )
        [spec] = _specs(tmp_path, _service("rucio", "bearer", mapping))
        registry = ServiceRegistry()
        registry.register(spec)

        assert (
            registry.required_permission_for_component(spec, "resource") == "__none__"
        )
        assert registry.required_permission_for_component(spec, "prompt") == "read_data"
        assert registry.mapped_tool_names(spec) == set()


class TestBuildIdentityTargets:
    def test_collects_targets_audiences_and_alias_join_per_kind(
        self, tmp_path: Path
    ) -> None:
        services = (
            _service("ami", "x509")
            + _service("krbsvc", "krb5")
            + _service("sxsvc", "servicex")
        )
        settings = _settings(
            tmp_path,
            services,
            identity_providers=[
                KeycloakBrokeredProviderConfig(alias="oidc", targets=["rucio"]),
                X509ProviderConfig(
                    voms="atlas",
                    alias="x509",
                    targets=["ami"],
                    service_url="http://v.invalid",
                ),
                KrbTokenProviderConfig(
                    alias="krb", targets=["krbsvc"], service_url="http://k.invalid"
                ),
                ServiceXTokenProviderConfig(
                    alias="sx", targets=["sxsvc"], service_url="http://s.invalid"
                ),
            ],
        )

        targets = build_identity_targets(settings, _specs(tmp_path, services))

        assert targets.x509_targets == ["ami"]
        assert targets.krb5_targets == ["krbsvc"]
        assert targets.servicex_targets == ["sxsvc"]
        assert targets.x509_audiences == {"ami": "ami"}
        assert targets.krb5_audiences == {"krbsvc": "krbsvc"}
        assert targets.servicex_audiences == {"sxsvc": "sxsvc"}
        assert targets.target_to_alias == {
            "rucio": "oidc",
            "ami": "x509",
            "krbsvc": "krb",
            "sxsvc": "sx",
        }
        assert targets.targets_by_kind == {
            "x509": ["ami"],
            "krb5": ["krbsvc"],
            "servicex": ["sxsvc"],
        }

    def test_credmon_adds_a_per_kind_audience_for_the_first_target(
        self, tmp_path: Path
    ) -> None:
        settings = _settings(
            tmp_path,
            "",
            identity_providers=[
                KrbTokenProviderConfig(
                    alias="krb",
                    targets=["krbsvc", "other"],
                    service_url="http://k.invalid",
                ),
            ],
            credmon_enabled=True,
            credmon_htcondor_api_url="http://condor.invalid",
            credmon_htcondor_api_token_file="/token",
            credmon_user_domain="example.org",
        )

        targets = build_identity_targets(settings, [])

        assert targets.krb5_audiences == {
            f"{settings.credmon_audience_prefix}krb5": "krbsvc"
        }
        assert targets.x509_audiences == {}

    @pytest.mark.parametrize(
        ("name", "auth_type", "message"),
        [
            pytest.param("ami", "x509", "not targeted by any x509", id="x509"),
            pytest.param("krbsvc", "krb5", "auth_type: krb5 services", id="krb5"),
        ],
    )
    def test_refuses_a_service_no_entry_covers(
        self, tmp_path: Path, name: str, auth_type: str, message: str
    ) -> None:
        services = _service(name, auth_type)
        settings = _settings(tmp_path, services, identity_providers=[])

        with pytest.raises(RuntimeError, match=message):
            build_identity_targets(settings, _specs(tmp_path, services))

    def test_result_is_an_identity_targets(self, tmp_path: Path) -> None:
        targets = build_identity_targets(_settings(tmp_path, ""), [])

        assert isinstance(targets, IdentityTargets)
        assert targets.target_to_alias == {}
