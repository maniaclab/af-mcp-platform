"""Tests for ServiceSpec/ServiceRegistry — the config-driven backend catalog
that both /v1/catalog and the /mcp aggregator's routing read from.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from conftest import TEST_SERVICES

from af_mcp_broker import shared_state
from af_mcp_broker.constants import SERVICE_LIST_FAILURE_TTL_SECONDS
from af_mcp_broker.service_registry import (
    _MAX_CALLER_LIST_FAILURES,
    ServiceRegistry,
    ServiceSpec,
    service_list_failure_key,
)
from af_mcp_broker.shared_state import InMemorySharedState

if TYPE_CHECKING:
    from pathlib import Path


def test_backend_spec_description_and_display_name_default_to_empty() -> None:
    spec = ServiceSpec(
        name="rucio",
        prefix="rucio",
        url="http://rucio-mcp/mcp",
        transport="http",
        required_permission="read_data",
    )
    assert spec.description == ""
    assert spec.display_name == ""


def test_registry_load_reads_description_and_display_name_from_yaml(
    tmp_path: Path,
) -> None:
    backends_yaml = tmp_path / "services.yaml"
    backends_yaml.write_text(
        "services:\n"
        "  - name: rucio\n"
        "    prefix: rucio\n"
        "    url: http://rucio-mcp/mcp\n"
        "    required_permission: read_data\n"
        "    display_name: Rucio\n"
        "    description: ATLAS distributed data management\n"
    )
    registry = ServiceRegistry()
    registry.load(str(backends_yaml))
    spec = registry.get("rucio")
    assert spec is not None
    assert spec.display_name == "Rucio"
    assert spec.description == "ATLAS distributed data management"


def test_shipped_backends_carry_display_name_and_description() -> None:
    """The shipped services.yaml must not ship description-less entries
    forever — every entry gets a real display_name/description."""
    registry = ServiceRegistry()
    registry.load(str(TEST_SERVICES))
    for spec in registry.all_services():
        assert spec.display_name, f"{spec.name} is missing display_name"
        assert spec.description, f"{spec.name} is missing description"


def test_backend_spec_required_permission_defaults_to_none() -> None:
    """Omitted required_permission means "no permission gate; the credential
    layer is the gate instead" (issue #60) -- distinct from the "__none__"
    sentinel, which is an explicit open-access opt-in."""
    spec = ServiceSpec(
        name="rucio",
        prefix="rucio",
        url="http://rucio-mcp/mcp",
        transport="http",
    )
    assert spec.required_permission is None


def test_registry_load_omitted_required_permission_is_none(tmp_path: Path) -> None:
    """services.yaml entries that omit required_permission must load as None,
    not silently default to "__none__" (open access) -- that would collapse
    the "credential layer is the gate" case into the "no gate at all" case."""
    backends_yaml = tmp_path / "services.yaml"
    backends_yaml.write_text(
        "services:\n  - name: rucio\n    prefix: rucio\n    url: http://rucio-mcp/mcp\n"
    )
    registry = ServiceRegistry()
    registry.load(str(backends_yaml))
    spec = registry.get("rucio")
    assert spec is not None
    assert spec.required_permission is None


async def test_recent_list_failure_absent_by_default() -> None:
    """A backend with no recorded tools/list failure reports None -- the
    common case for a healthy backend (issue #123's /v1/catalog status)."""
    registry = ServiceRegistry()
    assert await registry.recent_list_failure("rucio", "alice") is None


async def test_recent_list_failure_reflects_last_recorded_reason() -> None:
    """record_list_failure() is how the aggregator's _ObservableProxyProvider
    (see aggregator.py's _classify_list_failure) reports a classified
    tools/list failure so /v1/catalog can factor it into a backend's status
    without an extra live probe (issue #123). Last write wins -- no history
    is kept, only the most recent reason."""
    registry = ServiceRegistry()
    await registry.record_list_failure("rucio", "unauthorized", "alice")
    assert await registry.recent_list_failure("rucio", "alice") == "unauthorized"
    await registry.record_list_failure("rucio", "unavailable", "alice")
    assert await registry.recent_list_failure("rucio", "alice") == "unavailable"


async def test_clear_list_failure_removes_a_recorded_reason() -> None:
    """clear_list_failure() is how a successful tools/list (aggregator.py's
    _ObservableProxyProvider) un-records a stale failure once a backend
    recovers -- without it, recent_list_failure() would report a backend
    "unavailable" forever after a single transient blip."""
    registry = ServiceRegistry()
    await registry.record_list_failure("rucio", "unavailable", "alice")
    await registry.clear_list_failure("rucio", "alice")
    assert await registry.recent_list_failure("rucio", "alice") is None


async def test_clear_list_failure_is_a_noop_when_nothing_was_recorded() -> None:
    registry = ServiceRegistry()
    await registry.clear_list_failure("rucio", "alice")  # must not raise
    assert await registry.recent_list_failure("rucio", "alice") is None


async def test_caller_specific_list_failure_is_not_visible_to_other_subjects() -> None:
    """ "unauthorized"/"not_linked" describe one caller's credential, so a
    record made for alice must never be reported for bob."""
    registry = ServiceRegistry()
    await registry.record_list_failure("rucio", "unauthorized", "alice")
    assert await registry.recent_list_failure("rucio", "alice") == "unauthorized"
    assert await registry.recent_list_failure("rucio", "bob") is None


async def test_caller_specific_list_failure_is_scoped_to_its_service() -> None:
    registry = ServiceRegistry()
    await registry.record_list_failure("rucio", "not_linked", "alice")
    assert await registry.recent_list_failure("panda", "alice") is None


@pytest.mark.parametrize("reason", ["unavailable", "timeout"])
async def test_service_wide_list_failure_is_visible_to_every_subject(
    reason: str,
) -> None:
    """ "unavailable" and "timeout" are about the backend, true for every caller."""
    registry = ServiceRegistry()
    await registry.record_list_failure("rucio", reason, "alice")
    assert await registry.recent_list_failure("rucio", "alice") == reason
    assert await registry.recent_list_failure("rucio", "bob") == reason


async def test_successful_listing_clears_only_that_subjects_caller_specific_record() -> (
    None
):
    registry = ServiceRegistry()
    await registry.record_list_failure("rucio", "unauthorized", "alice")
    await registry.record_list_failure("rucio", "unauthorized", "bob")
    await registry.clear_list_failure("rucio", "alice")
    assert await registry.recent_list_failure("rucio", "alice") is None
    assert await registry.recent_list_failure("rucio", "bob") == "unauthorized"


async def test_successful_listing_clears_the_service_wide_record_for_everyone() -> None:
    registry = ServiceRegistry()
    await registry.record_list_failure("rucio", "unavailable", "alice")
    await registry.clear_list_failure("rucio", "bob")
    assert await registry.recent_list_failure("rucio", "alice") is None


async def test_caller_specific_list_failure_without_a_subject_is_not_recorded() -> None:
    """A listing with no identifiable caller has nobody to show a
    caller-specific reason to; recording it service-wide would reintroduce
    the cross-caller leak."""
    registry = ServiceRegistry()
    await registry.record_list_failure("rucio", "unauthorized", None)
    assert await registry.recent_list_failure("rucio", "alice") is None


async def test_caller_specific_list_failures_are_bounded() -> None:
    """Per-subject records are in-process memory keyed by subject, so they
    are capped; the least recently recorded entry is evicted first."""
    registry = ServiceRegistry()
    for i in range(_MAX_CALLER_LIST_FAILURES + 1):
        await registry.record_list_failure("rucio", "unauthorized", f"user-{i}")
    assert await registry.recent_list_failure("rucio", "user-0") is None
    assert (
        await registry.recent_list_failure("rucio", f"user-{_MAX_CALLER_LIST_FAILURES}")
        == "unauthorized"
    )
    assert await registry.recent_list_failure("rucio", "user-1") == "unauthorized"


class TestServiceWideListFailuresInSharedState:
    """Issue #719: a service-wide tools/list failure lives in SharedState, so every replica (and the daily report) reads the same status."""

    async def test_a_failure_recorded_on_one_replica_is_seen_on_another(self) -> None:
        store = InMemorySharedState()
        replica_a = ServiceRegistry(shared_state=store)
        replica_b = ServiceRegistry(shared_state=store)

        await replica_a.record_list_failure("rucio", "timeout", "alice")

        assert await replica_b.recent_list_failure("rucio", "bob") == "timeout"
        assert await store.get(service_list_failure_key("rucio")) == "timeout"

    async def test_a_success_on_one_replica_clears_the_failure_for_both(self) -> None:
        store = InMemorySharedState()
        replica_a = ServiceRegistry(shared_state=store)
        replica_b = ServiceRegistry(shared_state=store)
        await replica_a.record_list_failure("rucio", "unavailable", "alice")

        await replica_b.clear_list_failure("rucio", "bob")

        assert await replica_a.recent_list_failure("rucio", "alice") is None

    async def test_caller_specific_failures_stay_on_their_replica(self) -> None:
        store = InMemorySharedState()
        replica_a = ServiceRegistry(shared_state=store)
        replica_b = ServiceRegistry(shared_state=store)

        await replica_a.record_list_failure("rucio", "unauthorized", "alice")

        assert await replica_a.recent_list_failure("rucio", "alice") == "unauthorized"
        assert await replica_b.recent_list_failure("rucio", "alice") is None
        assert await store.get(service_list_failure_key("rucio")) is None

    async def test_a_failure_expires_after_its_ttl(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = [1000.0]
        monkeypatch.setattr(shared_state.time, "monotonic", lambda: now[0])
        registry = ServiceRegistry(
            shared_state=InMemorySharedState(), list_failure_ttl_seconds=60
        )
        await registry.record_list_failure("rucio", "unavailable", "alice")

        now[0] += 59
        assert await registry.recent_list_failure("rucio", "alice") == "unavailable"
        now[0] += 2
        assert await registry.recent_list_failure("rucio", "alice") is None

    def test_the_default_ttl_is_one_hour(self) -> None:
        assert SERVICE_LIST_FAILURE_TTL_SECONDS == 3600
