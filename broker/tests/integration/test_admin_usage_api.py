"""Tests for ``GET /v1/admin/usage/summary`` -- aggregate active-user counts for admins."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from af_mcp_broker.audit import AuditRecord

_DAY = 86400.0


def _record(subject: str, service: str, timestamp: float) -> AuditRecord:
    fields: dict[str, Any] = {
        "subject": subject,
        "uid": 1000,
        "permission": "read_data",
        "target": service,
        "action": f"{service}_list",
        "action_type": "read",
        "args_summary": "",
        "timestamp": timestamp,
        "request_id": f"req-{subject}",
        "mcp_service": service,
        "outcome": "success",
        "duration_ms": 10.0,
        "result_bytes": 100,
        "result_tokens_est": 25,
    }
    return AuditRecord(**fields)


@pytest.fixture
def summary_client(app_client_factory, make_principal, monkeypatch):
    """Yield ``(client, as_principal)`` with usage spread over the windows."""
    with app_client_factory() as (client, state):
        store = client.app.state.broker.usage_store
        now = time.time()

        async def _seed() -> None:
            await store.record(_record("sub-ada", "rucio", now))
            await store.record(_record("sub-ada", "rucio", now - 1 * _DAY))
            await store.record(_record("sub-grace", "condor", now - 20 * _DAY))
            await store.record(_record("sub-alan", "rucio", now - 60 * _DAY))
            await store.record(_record("sub-linus", "condor", now - 200 * _DAY))

        asyncio.run(_seed())

        def as_principal(*, admin: bool) -> None:
            groups = ["atlas", "af-admins"] if admin else ["atlas"]
            state["principal"] = make_principal(
                subject="admin-sub", uid=1000, groups=groups
            )

        as_principal(admin=True)
        yield client, as_principal


def test_non_admin_is_403(summary_client) -> None:
    client, as_principal = summary_client
    as_principal(admin=False)

    resp = client.get("/v1/admin/usage/summary")

    assert resp.status_code == 403, resp.text


def test_counts_per_trailing_window_including_retention(summary_client) -> None:
    client, _ = summary_client

    resp = client.get("/v1/admin/usage/summary")

    assert resp.status_code == 200, resp.text
    first_day = (datetime.now(tz=UTC) - timedelta(days=200)).date()
    assert resp.json() == {
        "first_day": first_day.isoformat(),
        "windows": [
            {
                "days": 7,
                "active_subjects": 1,
                "total_calls": 2,
                "calls_by_service": {"rucio": 2},
                "users_by_service": {"rucio": 1},
            },
            {
                "days": 30,
                "active_subjects": 2,
                "total_calls": 3,
                "calls_by_service": {"condor": 1, "rucio": 2},
                "users_by_service": {"condor": 1, "rucio": 1},
            },
            {
                "days": 90,
                "active_subjects": 3,
                "total_calls": 4,
                "calls_by_service": {"condor": 1, "rucio": 3},
                "users_by_service": {"condor": 1, "rucio": 2},
            },
            # usage_retention_days (365 by default)
            {
                "days": 365,
                "active_subjects": 4,
                "total_calls": 5,
                "calls_by_service": {"condor": 2, "rucio": 3},
                "users_by_service": {"condor": 2, "rucio": 2},
            },
        ],
        # Every record, from the first day with one through today.
        "all_records": {
            "days": 201,
            "active_subjects": 4,
            "total_calls": 5,
            "calls_by_service": {"condor": 2, "rucio": 3},
            "users_by_service": {"condor": 2, "rucio": 2},
        },
    }


def test_an_empty_store_has_no_first_day_and_no_all_records_window(
    app_client_factory, make_principal
) -> None:
    with app_client_factory() as (client, state):
        state["principal"] = make_principal(
            subject="admin-sub", uid=1000, groups=["atlas", "af-admins"]
        )

        body = client.get("/v1/admin/usage/summary").json()

    assert body["first_day"] is None
    assert body["all_records"] is None


def test_response_carries_no_subjects(summary_client) -> None:
    client, _ = summary_client

    body = client.get("/v1/admin/usage/summary").text

    assert "sub-" not in body


@pytest.mark.parametrize(
    ("retention", "expected"),
    [("0", [7, 30, 90]), ("30", [7, 30, 90]), ("180", [7, 30, 90, 180])],
)
def test_retention_window_is_added_once_and_only_when_set(
    app_client_factory, make_principal, monkeypatch, retention: str, expected: list[int]
) -> None:
    monkeypatch.setenv("USAGE_RETENTION_DAYS", retention)
    with app_client_factory() as (client, state):
        state["principal"] = make_principal(
            subject="admin-sub", uid=1000, groups=["atlas", "af-admins"]
        )

        body = client.get("/v1/admin/usage/summary").json()

    assert [w["days"] for w in body["windows"]] == expected
