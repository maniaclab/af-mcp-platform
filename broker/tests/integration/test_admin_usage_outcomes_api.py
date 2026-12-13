"""Tests for ``GET /v1/admin/usage/outcomes`` -- every user's tool-call outcomes over a window, for admins."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from af_mcp_broker.audit import AuditRecord

NOW = datetime.now(tz=UTC)


def _record(subject: str, at: datetime, **overrides: Any) -> AuditRecord:
    fields: dict[str, Any] = {
        "subject": subject,
        "uid": 1000,
        "permission": "read_data",
        "target": "rucio",
        "action": "rucio_get_did",
        "action_type": "read",
        "args_summary": "",
        "timestamp": at.timestamp(),
        "request_id": f"req-{subject}",
        "mcp_service": "rucio",
        "outcome": "success",
        "duration_ms": 10.0,
    }
    fields.update(overrides)
    return AuditRecord(**fields)


@pytest.fixture
def outcomes_client(app_client_factory, make_principal):
    """Yield ``(client, as_principal)`` with a few successes and one timeout."""
    with app_client_factory() as (client, state):
        store = client.app.state.broker.usage_store

        async def _seed() -> None:
            await store.record(_record("sub-ada", NOW - timedelta(minutes=5)))
            await store.record(
                _record(
                    "sub-ada",
                    NOW - timedelta(minutes=4),
                    outcome="error",
                    error_class="backend_timeout",
                    error="timed out after 30s",
                    duration_ms=30000.0,
                )
            )
            await store.record(
                _record(
                    "sub-grace",
                    NOW - timedelta(minutes=3),
                    mcp_service="condor",
                    action="condor_q",
                )
            )
            # Outside the default 24-hour window.
            await store.record(_record("sub-alan", NOW - timedelta(days=2)))

        asyncio.run(_seed())

        def as_principal(*, admin: bool) -> None:
            groups = ["atlas", "af-admins"] if admin else ["atlas"]
            state["principal"] = make_principal(
                subject="admin-sub", uid=1000, groups=groups
            )

        as_principal(admin=True)
        yield client, as_principal


def test_non_admin_is_403(outcomes_client) -> None:
    client, as_principal = outcomes_client
    as_principal(admin=False)

    resp = client.get("/v1/admin/usage/outcomes")

    assert resp.status_code == 403, resp.text


def test_defaults_to_the_last_24_hours_grouped_by_method(outcomes_client) -> None:
    client, _ = outcomes_client

    resp = client.get("/v1/admin/usage/outcomes")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["group_by"] == "method"
    assert body["totals"] == {"calls": 3, "errors": 1}
    # condor_q, without an error, is left out by default.
    assert [(g["key"], g["calls"], g["errors"]) for g in body["groups"]] == [
        ("rucio_get_did", 2, 1),
    ]
    (failure,) = body["top_errors"]
    assert failure["error_class"] == "backend_timeout"
    assert failure["error"] == "timed out after 30s"
    assert failure["fingerprint"] == "timed out after <num>s"
    assert failure["audit_id"]
    assert failure["recurring"] is False


def test_include_error_free_lists_groups_without_errors(outcomes_client) -> None:
    client, _ = outcomes_client

    resp = client.get("/v1/admin/usage/outcomes", params={"include_error_free": "true"})

    assert resp.status_code == 200, resp.text
    assert [(g["key"], g["errors"]) for g in resp.json()["groups"]] == [
        ("rucio_get_did", 1),
        ("condor_q", 0),
    ]


def test_query_parameters_choose_the_window_grouping_and_filters(
    outcomes_client,
) -> None:
    client, _ = outcomes_client
    since = (NOW - timedelta(days=3)).isoformat()
    until = (NOW + timedelta(minutes=1)).isoformat()

    resp = client.get(
        "/v1/admin/usage/outcomes",
        params={
            "since": since,
            "until": until,
            "group_by": "subject",
            "service": "rucio",
            "include_error_free": "true",
        },
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["service"] == "rucio"
    assert {g["key"]: g["calls"] for g in body["groups"]} == {
        "sub-ada": 2,
        "sub-alan": 1,
    }


@pytest.mark.parametrize(
    "params",
    [
        # Backwards.
        {"since": NOW.isoformat(), "until": (NOW - timedelta(hours=1)).isoformat()},
        # Wider than the widest window.
        {"since": (NOW - timedelta(days=40)).isoformat(), "until": NOW.isoformat()},
        {"group_by": "token"},
        {"error_limit": 0},
    ],
)
def test_an_invalid_request_is_422(outcomes_client, params: dict[str, str]) -> None:
    client, _ = outcomes_client

    resp = client.get("/v1/admin/usage/outcomes", params=params)

    assert resp.status_code == 422, resp.text
