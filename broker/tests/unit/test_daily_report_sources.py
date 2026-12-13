"""The daily report's Services section read from the shared state store (issue #719): each service's status is the broker replicas' last listing failure, not a probe from the job pod."""

from __future__ import annotations

import pytest

from af_mcp_broker.reports.daily import ReportSourceUnavailableError, ServiceLine
from af_mcp_broker.reports.sources import (
    SERVICES_WITHOUT_SHARED_STATE,
    BrokerDailyReportSource,
)
from af_mcp_broker.service_registry import ServiceSpec, service_list_failure_key
from af_mcp_broker.shared_state import InMemorySharedState, SharedState


def _spec(name: str, exclude_tools: dict[str, str] | None = None) -> ServiceSpec:
    return ServiceSpec(
        name=name,
        prefix=name,
        url=f"http://{name}.invalid/mcp",
        transport="http",
        required_permission="read_data",
        exclude_tools=exclude_tools or {},
    )


def _source(shared_state: SharedState | None) -> BrokerDailyReportSource:
    unavailable = {} if shared_state else {"services": SERVICES_WITHOUT_SHARED_STATE}
    return BrokerDailyReportSource(
        outbox=None,  # type: ignore[arg-type]  # services() never reads it
        feedback=None,
        services=[
            _spec("rucio", {"delete_rule": "Deletes replicas."}),
            _spec("panda"),
            _spec("condor"),
        ],
        shared_state=shared_state,
        usage=None,
        maintenance=None,
        user_search=None,
        credmon_state=None,
        unavailable=unavailable,
    )


async def test_each_service_shows_the_status_the_replicas_recorded() -> None:
    store = InMemorySharedState()
    await store.set(service_list_failure_key("panda"), "unavailable", 60)
    await store.set(service_list_failure_key("condor"), "timeout", 60)

    lines = await _source(store).services()

    assert lines == [
        ServiceLine(name="rucio", status="available", excluded_tools=1),
        ServiceLine(name="panda", status="unavailable", excluded_tools=0),
        ServiceLine(name="condor", status="unavailable (timeout)", excluded_tools=0),
    ]


async def test_without_a_shared_store_the_section_says_what_to_set() -> None:
    with pytest.raises(ReportSourceUnavailableError) as raised:
        await _source(None).services()

    assert str(raised.value) == SERVICES_WITHOUT_SHARED_STATE
    assert "SHARED_STATE_URL" in SERVICES_WITHOUT_SHARED_STATE
    assert "broker.sharedState" in SERVICES_WITHOUT_SHARED_STATE
