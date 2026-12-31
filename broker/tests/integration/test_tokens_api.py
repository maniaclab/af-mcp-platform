"""Tests for POST/GET/DELETE /v1/tokens — broker-issued identity PAT bootstrap (issue #144 step 2a).

These exercise the real app through ``app_client``/``app_client_factory``
(see conftest.py). Unlike the RFC 8693 design this replaces, minting needs no
Keycloak call at all -- no fake HTTP client to install, no client-credential
env vars to set.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import time
from typing import TYPE_CHECKING, Any

import pytest
from rate_limited_helpers import assert_rate_limited_shape
from request_logging_support import _capturing_info

from af_mcp_broker import identity
from af_mcp_broker import retry_after as retry_after_module
from af_mcp_broker.api.auth import keycloak_dependency
from af_mcp_broker.app import app
from af_mcp_broker.config import get_settings
from af_mcp_broker.pat import PAT_PREFIX
from af_mcp_broker.token_registry import TokenRecord
from af_mcp_broker.tokens import service as tokens_service

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi.testclient import TestClient

    from af_mcp_broker.audit import AuditRecord

_AUTH = {"Authorization": "Bearer test"}

# A JWT looks like three base64url segments joined by dots. Used to assert
# list/detail payloads never carry a token-shaped string anywhere -- not
# just that the "token" key is absent.
_JWT_SHAPED = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def _mint(
    client: TestClient,
    *,
    name: str | None = "claude-desktop",
    note: str | None = None,
    expires_in_days: int | None = None,
    never_expires: bool = False,
    permissions: list[str] | None = None,
):
    body: dict = {}
    if name is not None:
        body["name"] = name
    if note is not None:
        body["note"] = note
    if expires_in_days is not None:
        body["expires_in_days"] = expires_in_days
    if never_expires:
        body["never_expires"] = True
    if permissions is not None:
        body["permissions"] = permissions
    return client.post("/v1/tokens", json=body, headers=_AUTH)


def test_mint_happy_path(app_client: tuple[TestClient, dict]) -> None:
    client, _ = app_client
    resp = _mint(client, name="claude-desktop")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert isinstance(body["token"], str)
    assert body["token"].startswith(PAT_PREFIX)
    assert isinstance(body["lookup_id"], str)
    assert body["lookup_id"]
    assert body["token"].split("_")[2] == body["lookup_id"]
    assert body["name"] == "claude-desktop"
    created_at = dt.datetime.fromisoformat(body["created_at"])
    assert created_at < dt.datetime.fromisoformat(body["expires_at"])


def test_mint_without_name_generates_a_default(
    app_client: tuple[TestClient, dict],
) -> None:
    client, _ = app_client
    resp = _mint(client, name=None)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["name"].startswith("mcp-")
    assert body["lookup_id"][:8] in body["name"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("name", "x" * 201, id="name_above_max_length"),
        pytest.param("expires_in_days", 0, id="expires_in_days_below_minimum"),
        pytest.param("expires_in_days", 3651, id="expires_in_days_above_maximum"),
        pytest.param("note", "x" * 257, id="note_above_max_length"),
    ],
)
def test_mint_rejects_out_of_range_field(
    app_client: tuple[TestClient, dict], field: str, value: object
) -> None:
    client, _ = app_client
    resp = _mint(client, **{field: value})
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["loc"] == ["body", field]
    assert _listed_ids(client) == set()


def test_mint_duplicate_name_returns_409(app_client: tuple[TestClient, dict]) -> None:
    """`name` is a unique-per-principal identifier -- minting a second token
    with a name already in use by an active token for the same principal
    must fail clearly rather than silently creating two rows with the same
    displayed name."""
    client, _ = app_client
    first = _mint(client, name="claude-desktop")
    assert first.status_code == 200, first.text

    second = _mint(client, name="claude-desktop")
    assert second.status_code == 409, second.text
    assert "claude-desktop" in second.json()["detail"]


def test_mint_duplicate_name_is_case_insensitive(
    app_client: tuple[TestClient, dict],
) -> None:
    client, _ = app_client
    first = _mint(client, name="Claude-Desktop")
    assert first.status_code == 200, first.text

    second = _mint(client, name="claude-desktop")
    assert second.status_code == 409, second.text
    assert second.json()["detail"] == "Token name 'claude-desktop' is already in use."


def test_mint_duplicate_name_allowed_after_first_token_revoked(
    app_client: tuple[TestClient, dict],
) -> None:
    """Collisions with dead (revoked) tokens are allowed -- rejecting them
    would be confusing, since the dead token cannot be mistaken for
    the new one."""
    client, _ = app_client
    first = _mint(client, name="claude-desktop")
    lookup_id = first.json()["lookup_id"]
    revoke_resp = client.delete(f"/v1/tokens/{lookup_id}", headers=_AUTH)
    assert revoke_resp.status_code == 200, revoke_resp.text

    second = _mint(client, name="claude-desktop")
    assert second.status_code == 200, second.text
    assert second.json()["name"] == "claude-desktop"
    assert second.json()["lookup_id"] != lookup_id


def test_mint_default_expiry_is_90_days(app_client: tuple[TestClient, dict]) -> None:

    client, _ = app_client
    resp = _mint(client)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    expires_at = dt.datetime.fromisoformat(body["expires_at"])
    created_at = dt.datetime.fromisoformat(body["created_at"])
    delta_days = (expires_at - created_at).total_seconds() / 86400
    assert 89.9 < delta_days < 90.1


def test_mint_custom_expires_in_days(app_client: tuple[TestClient, dict]) -> None:

    client, _ = app_client
    resp = _mint(client, expires_in_days=7)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    expires_at = dt.datetime.fromisoformat(body["expires_at"])
    created_at = dt.datetime.fromisoformat(body["created_at"])
    delta_days = (expires_at - created_at).total_seconds() / 86400
    assert 6.9 < delta_days < 7.1


def test_mint_never_expires_is_explicit_opt_in(
    app_client: tuple[TestClient, dict],
) -> None:
    client, _ = app_client
    resp = _mint(client, never_expires=True)
    assert resp.status_code == 200, resp.text
    assert resp.json()["expires_at"] is None

    listed = client.get("/v1/tokens", headers=_AUTH)
    assert listed.json()[0]["expires_at"] is None


def test_mint_rejects_never_expires_and_expires_in_days_together(
    app_client: tuple[TestClient, dict],
) -> None:
    client, _ = app_client
    resp = _mint(client, never_expires=True, expires_in_days=5)
    assert resp.status_code == 422, resp.text
    assert _listed_ids(client) == set()


def test_mint_note_round_trips_through_list(
    app_client: tuple[TestClient, dict],
) -> None:
    """`note` (issue #116) is a free-text, purely self-descriptive field --
    not consumed by the broker, just stored and shown back."""
    client, _ = app_client
    mint_resp = _mint(client, name="claude-desktop", note="for the CI bot")
    assert mint_resp.status_code == 200, mint_resp.text
    assert mint_resp.json()["note"] == "for the CI bot"

    listed = client.get("/v1/tokens", headers=_AUTH)
    assert listed.status_code == 200, listed.text
    assert listed.json()[0]["note"] == "for the CI bot"


def test_mint_note_absent_by_default(app_client: tuple[TestClient, dict]) -> None:
    client, _ = app_client
    mint_resp = _mint(client, name="claude-desktop")
    assert mint_resp.status_code == 200, mint_resp.text
    assert mint_resp.json()["note"] is None

    listed = client.get("/v1/tokens", headers=_AUTH)
    assert listed.json()[0]["note"] is None


# ---------------------------------------------------------------------------
# Permission PATs (issue #144 step 4). app_client_factory's default principal
# is in the "atlas" group, which the shipped policy.yaml maps to read_data,
# read_metadata, read_monitoring, submit_jobs, manage_jobs, launch_compute,
# manage_jupyter, read_files -- but never "admin" (that's af-admins only).
# ---------------------------------------------------------------------------


def test_mint_without_permissions_returns_none_permission_grant(
    app_client: tuple[TestClient, dict],
) -> None:
    """Omitting `permissions` (the default) mints an ordinary identity PAT
    -- permission_grant must be None, not an empty list, both in the mint
    response and the subsequent list."""
    client, _ = app_client
    mint_resp = _mint(client, name="claude-desktop")
    assert mint_resp.status_code == 200, mint_resp.text
    assert mint_resp.json()["permission_grant"] is None

    listed = client.get("/v1/tokens", headers=_AUTH)
    assert listed.json()[0]["permission_grant"] is None


def test_mint_with_permissions_subset_of_current_succeeds(
    app_client: tuple[TestClient, dict],
) -> None:
    client, _ = app_client
    mint_resp = _mint(client, name="ci-bot", permissions=["read_data", "submit_jobs"])
    assert mint_resp.status_code == 200, mint_resp.text
    assert sorted(mint_resp.json()["permission_grant"]) == ["read_data", "submit_jobs"]

    listed = client.get("/v1/tokens", headers=_AUTH)
    assert sorted(listed.json()[0]["permission_grant"]) == ["read_data", "submit_jobs"]


def test_mint_rejects_permission_the_caller_does_not_currently_hold(
    app_client: tuple[TestClient, dict],
) -> None:
    """ "admin" is not among atlas's group_permissions -- requesting it must
    fail with a clear error naming it, and mint nothing at all."""
    client, _ = app_client
    resp = _mint(client, name="over-broad", permissions=["read_data", "admin"])
    assert resp.status_code == 400, resp.text
    assert "admin" in resp.json()["detail"]
    # "read_data" is legitimately held -- it must not be named as offending.
    assert "read_data" not in resp.json()["detail"]

    listed = client.get("/v1/tokens", headers=_AUTH)
    assert listed.json() == []


def test_mint_empty_permissions_list_mints_a_permission_pat_with_no_permissions(
    app_client: tuple[TestClient, dict],
) -> None:
    """`permissions: []` is a deliberate, if unusual, opt-in -- distinct
    from omitting the field entirely -- and must round-trip as an empty
    list, not None."""
    client, _ = app_client
    mint_resp = _mint(client, name="no-op-token", permissions=[])
    assert mint_resp.status_code == 200, mint_resp.text
    assert mint_resp.json()["permission_grant"] == []


def test_mint_rate_limit_11th_call_429(app_client: tuple[TestClient, dict]) -> None:
    client, _ = app_client
    for i in range(10):
        resp = _mint(client, name=f"token-{i}")
        assert resp.status_code == 200, resp.text

    resp = _mint(client, name="eleventh")
    body = assert_rate_limited_shape(resp)
    assert 0 < body["retry_after_seconds"] <= 3600
    assert str(body["retry_after_seconds"]) in body["detail"]


def test_mint_rate_limit_logs_the_dedicated_event(
    app_client: tuple[TestClient, dict], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = app_client
    for i in range(10):
        assert _mint(client, name=f"token-{i}").status_code == 200
    events = _capturing_info(monkeypatch, retry_after_module.logger)

    resp = _mint(client, name="eleventh")

    [event] = [e for e in events if e["event"] == "rate_limit.exceeded"]
    assert event["limiter"] == "pat_mint"
    assert event["retry_after_seconds"] == resp.json()["retry_after_seconds"]


def test_list_returns_own_tokens_only(
    app_client: tuple[TestClient, dict],
    make_principal: Callable[..., object],
) -> None:
    client, state = app_client
    mint_resp = _mint(client, name="mine")
    assert mint_resp.status_code == 200, mint_resp.text

    listed = client.get("/v1/tokens", headers=_AUTH)
    assert listed.status_code == 200, listed.text
    rows = listed.json()
    assert len(rows) == 1
    assert rows[0]["name"] == "mine"
    assert "token" not in rows[0]  # never re-exposed

    # A different principal must never see the first user's tokens.
    state["principal"] = make_principal(
        uid=99999, groups=["atlas"], subject="sub-other"
    )
    listed_other = client.get("/v1/tokens", headers=_AUTH)
    assert listed_other.status_code == 200, listed_other.text
    assert listed_other.json() == []


def test_list_and_mint_responses_never_leak_a_jwt_shaped_string(
    app_client: tuple[TestClient, dict],
) -> None:
    """The registry never re-exposes anything a token could be
    reconstructed from. Scan the *raw* response bodies (not just specific
    keys) so a renamed or newly-added field can't silently smuggle a token
    value back out."""
    client, _ = app_client
    mint_resp = _mint(client, name="scan-me")
    assert mint_resp.status_code == 200, mint_resp.text
    minted_token = mint_resp.json()["token"]

    listed = client.get("/v1/tokens", headers=_AUTH)
    assert listed.status_code == 200, listed.text
    assert minted_token not in listed.text
    assert not _JWT_SHAPED.search(listed.text)

    lookup_id = mint_resp.json()["lookup_id"]
    revoke_resp = client.delete(f"/v1/tokens/{lookup_id}", headers=_AUTH)
    assert minted_token not in revoke_resp.text


def test_revoke_success_then_list_shows_revoked_row(
    app_client: tuple[TestClient, dict],
) -> None:
    """Revoking marks the row revoked rather than removing it (issue #115),
    so the portal can show a revoked/active/expired status."""
    client, _ = app_client
    mint_resp = _mint(client, name="to-revoke")
    lookup_id = mint_resp.json()["lookup_id"]

    revoke_resp = client.delete(f"/v1/tokens/{lookup_id}", headers=_AUTH)
    assert revoke_resp.status_code == 200, revoke_resp.text
    assert revoke_resp.json()["lookup_id"] == lookup_id
    assert revoke_resp.json()["revoked"] is True

    listed = client.get("/v1/tokens", headers=_AUTH)
    assert listed.status_code == 200, listed.text
    rows = listed.json()
    assert len(rows) == 1
    assert rows[0]["lookup_id"] == lookup_id
    assert rows[0]["revoked_at"] is not None


def test_revoke_non_owned_lookup_id_403(
    app_client: tuple[TestClient, dict],
    make_principal: Callable[..., object],
) -> None:
    client, state = app_client
    owner_sub = state["principal"].subject
    mint_resp = _mint(client, name="owned-by-first-user")
    lookup_id = mint_resp.json()["lookup_id"]

    state["principal"] = make_principal(
        uid=99999, groups=["atlas"], subject="sub-other"
    )
    revoke_resp = client.delete(f"/v1/tokens/{lookup_id}", headers=_AUTH)
    assert revoke_resp.status_code == 403, revoke_resp.text
    assert revoke_resp.json() == {"detail": "Not your token"}

    # The owner's token is untouched.
    state["principal"] = make_principal(uid=1000, groups=["atlas"], subject=owner_sub)
    [row] = client.get("/v1/tokens", headers=_AUTH).json()
    assert row["lookup_id"] == lookup_id
    assert row["revoked_at"] is None


def test_revoke_unknown_lookup_id_404(app_client: tuple[TestClient, dict]) -> None:
    client, _ = app_client
    resp = client.delete("/v1/tokens/does-not-exist", headers=_AUTH)
    assert resp.status_code == 404, resp.text
    assert resp.json() == {"detail": "Unknown token"}


def test_revoke_marks_the_record_revoked(
    app_client: tuple[TestClient, dict],
) -> None:
    """Confirms DELETE /v1/tokens/{lookup_id} reaches the same token_registry
    app.state wires into /mcp's PAT validation path, which enforces
    ``revoked_at`` on the record -- end-to-end enforcement itself (a revoked
    PAT rejecting a real request) is covered directly against
    pat_auth.resolve_pat_principal and test_mcp_middleware_identity.py."""
    client, _ = app_client
    mint_resp = _mint(client, name="to-be-revoked")
    lookup_id = mint_resp.json()["lookup_id"]

    before = dt.datetime.now(dt.UTC).replace(microsecond=0)
    client.delete(f"/v1/tokens/{lookup_id}", headers=_AUTH)

    rows = {r["lookup_id"]: r for r in client.get("/v1/tokens", headers=_AUTH).json()}
    revoked_at = dt.datetime.fromisoformat(rows[lookup_id]["revoked_at"])
    assert before <= revoked_at <= dt.datetime.now(dt.UTC)


# ---------------------------------------------------------------------------
# Mint/revoke audit records are authoritative: each field is asserted, and a
# failed audit write fails the request rather than being swallowed.
# ---------------------------------------------------------------------------


def test_mint_writes_one_audit_record_with_every_field(
    app_client: tuple[TestClient, dict], audited: list[AuditRecord]
) -> None:
    client, state = app_client
    before = time.time()

    body = _mint(client, name="audited-mint").json()

    after = time.time()
    [record] = audited
    principal = state["principal"]
    lookup_id = body["lookup_id"]
    assert record.subject == principal.subject
    assert record.uid == principal.uid
    assert record.permission == "tokens"
    assert record.target == "mcp-gateway"
    assert record.action == "token.minted"
    assert record.action_type == "state_change"
    assert record.args_summary == (
        f"lookup_id={lookup_id} name='audited-mint' never_expires=False "
        f"expires_at={body['expires_at']} permissions=all via=api"
    )
    assert record.token_id == lookup_id
    assert record.audit_id == lookup_id
    assert before <= record.timestamp <= after
    assert body["token"] not in record.args_summary


def test_mint_never_expires_is_recorded_in_the_audit_summary(
    app_client: tuple[TestClient, dict], audited: list[AuditRecord]
) -> None:
    client, _ = app_client

    body = _mint(client, name="forever", never_expires=True).json()

    [record] = audited
    assert record.args_summary == (
        f"lookup_id={body['lookup_id']} name='forever' never_expires=True "
        "expires_at=none permissions=all via=api"
    )


def test_mint_permission_grant_is_recorded_in_the_audit_summary(
    app_client: tuple[TestClient, dict], audited: list[AuditRecord]
) -> None:
    client, _ = app_client

    body = _mint(client, name="scoped", permissions=["submit_jobs", "read_data"]).json()

    [record] = audited
    assert record.args_summary == (
        f"lookup_id={body['lookup_id']} name='scoped' never_expires=False "
        f"expires_at={body['expires_at']} permissions=read_data,submit_jobs via=api"
    )
    assert body["token"] not in record.args_summary


def test_revoke_writes_one_audit_record_with_every_field(
    app_client: tuple[TestClient, dict], audited: list[AuditRecord]
) -> None:
    client, state = app_client
    lookup_id = _mint(client, name="audited-revoke").json()["lookup_id"]
    audited.clear()
    before = time.time()

    resp = client.delete(f"/v1/tokens/{lookup_id}", headers=_AUTH)

    after = time.time()
    assert resp.status_code == 200, resp.text
    [record] = audited
    principal = state["principal"]
    assert record.subject == principal.subject
    assert record.uid == principal.uid
    assert record.permission == "tokens"
    assert record.target == "mcp-gateway"
    assert record.action == "token.revoked"
    assert record.action_type == "state_change"
    assert record.args_summary == f"lookup_id={lookup_id}"
    assert record.token_id == lookup_id
    assert record.audit_id == lookup_id
    assert before <= record.timestamp <= after


def test_revoke_of_unknown_or_foreign_token_writes_no_audit_record(
    app_client: tuple[TestClient, dict],
    audited: list[AuditRecord],
    make_principal: Callable[..., object],
) -> None:
    client, state = app_client
    lookup_id = _mint(client, name="foreign").json()["lookup_id"]
    audited.clear()

    assert client.delete("/v1/tokens/missing", headers=_AUTH).status_code == 404
    state["principal"] = make_principal(uid=99999, groups=["atlas"], subject="sub-x")
    assert client.delete(f"/v1/tokens/{lookup_id}", headers=_AUTH).status_code == 403

    assert audited == []


@pytest.fixture
def failing_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fail(record: AuditRecord) -> None:
        raise OSError("audit sink unavailable")

    monkeypatch.setattr(tokens_service, "write_audit", _fail)


def test_mint_fails_when_the_audit_write_fails(
    app_client: tuple[TestClient, dict], failing_audit: None
) -> None:
    client, _ = app_client

    with pytest.raises(OSError, match="audit sink unavailable"):
        _mint(client, name="unaudited")


def test_revoke_fails_when_the_audit_write_fails(
    app_client: tuple[TestClient, dict], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = app_client
    lookup_id = _mint(client, name="unaudited-revoke").json()["lookup_id"]

    async def _fail(record: AuditRecord) -> None:
        raise OSError("audit sink unavailable")

    monkeypatch.setattr(tokens_service, "write_audit", _fail)

    with pytest.raises(OSError, match="audit sink unavailable"):
        client.delete(f"/v1/tokens/{lookup_id}", headers=_AUTH)


# ---------------------------------------------------------------------------
# /v1 stays Keycloak-JWT-only -- a PAT must never authenticate here (issue
# #144's security-load-bearing design point: a PAT minting further PATs
# would make a leaked credential self-renewing). keycloak_dependency is
# overridden by app_client_factory for every OTHER test in this module (so
# they can exercise the route logic without a real JWT) -- this test instead
# removes that override and asserts against the real dependency, since the
# whole point is proving a PAT-shaped bearer is rejected by the actual
# authentication path, not the test double.
# ---------------------------------------------------------------------------


def test_pat_is_rejected_on_v1(app_client: tuple[TestClient, dict]) -> None:

    client, _ = app_client
    mint_resp = _mint(client, name="for-v1-rejection-test")
    assert mint_resp.status_code == 200, mint_resp.text
    pat = mint_resp.json()["token"]

    # Prime the JWKS cache for the real Settings this app instance loaded
    # (app_client_factory points OIDC_ISSUER at an unreachable host) so
    # get_principal fails on "no key matches" rather than a network error --
    # the point of this test is that a PAT is rejected as an ordinary invalid
    # JWT, not that the JWKS endpoint happens to be unreachable in tests.
    settings = get_settings()
    identity._jwks_cache[settings.oidc_jwks_uri] = identity._JwksEntry(
        keys=[], fetched_at=time.monotonic()
    )

    # Remove app_client_factory's dependency_overrides so this request goes
    # through the REAL keycloak_dependency -- a PAT is not a valid JWT, so it
    # must be rejected by ordinary JWT decoding, not by any PAT-aware logic
    # (there is none on /v1).
    saved = app.dependency_overrides.pop(keycloak_dependency, None)
    try:
        resp = client.get("/v1/tokens", headers={"Authorization": f"Bearer {pat}"})
    finally:
        if saved is not None:
            app.dependency_overrides[keycloak_dependency] = saved
        identity._jwks_cache.pop(settings.oidc_jwks_uri, None)

    assert resp.status_code == 401, resp.text
    assert resp.json()["detail"] == "Invalid or expired token"


def test_missing_bearer_still_401_on_v1(app_client: tuple[TestClient, dict]) -> None:
    """Sanity check that the override-removal technique above actually
    exercises the real dependency (i.e. isn't accidentally still bypassed)."""
    client, _ = app_client

    saved = app.dependency_overrides.pop(keycloak_dependency, None)
    try:
        resp = client.get("/v1/tokens")
    finally:
        if saved is not None:
            app.dependency_overrides[keycloak_dependency] = saved

    assert resp.status_code == 401, resp.text
    assert resp.json()["detail"] == "Not authenticated"


# ---------------------------------------------------------------------------
# Deleting revoked/expired rows -- DELETE /v1/tokens/{lookup_id}/record and
# DELETE /v1/tokens?inactive=true. An active token is never deletable; it
# must be revoked first.
# ---------------------------------------------------------------------------


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch) -> list[AuditRecord]:
    records: list[AuditRecord] = []

    async def _capture(record: AuditRecord) -> None:
        records.append(record)

    monkeypatch.setattr(tokens_service, "write_audit", _capture)
    return records


def _seed_expired(app_state: Any, *, principal_id: str, lookup_id: str) -> None:
    """Add an already-expired record straight to the app's registry backend.

    Must be the LAST add in a test: the in-memory backend self-sweeps expired
    records, across all principals, on every ``add()``.
    """
    now = time.time()
    asyncio.run(
        app_state.token_registry._backend.add(
            TokenRecord(
                lookup_id=lookup_id,
                principal_id=principal_id,
                secret_hash="unused",
                name=f"expired-{lookup_id}",
                created_at=now - 100,
                expires_at=now - 10,
                revoked_at=None,
                last_used_at=None,
            )
        )
    )


def _listed_ids(client: TestClient) -> set[str]:
    return {r["lookup_id"] for r in client.get("/v1/tokens", headers=_AUTH).json()}


def test_delete_record_refuses_an_active_token(
    app_client: tuple[TestClient, dict],
) -> None:
    client, _ = app_client
    lookup_id = _mint(client, name="still-active").json()["lookup_id"]

    resp = client.delete(f"/v1/tokens/{lookup_id}/record", headers=_AUTH)

    assert resp.status_code == 409, resp.text
    assert "revoke" in resp.json()["detail"].lower()
    assert lookup_id in _listed_ids(client)


def test_delete_record_removes_a_revoked_token(
    app_client: tuple[TestClient, dict], audited: list[AuditRecord]
) -> None:
    client, state = app_client
    lookup_id = _mint(client, name="to-clear").json()["lookup_id"]
    client.delete(f"/v1/tokens/{lookup_id}", headers=_AUTH)

    resp = client.delete(f"/v1/tokens/{lookup_id}/record", headers=_AUTH)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"lookup_id": lookup_id, "deleted": True}
    assert lookup_id not in _listed_ids(client)
    deleted = [r for r in audited if r.action == "token.deleted"]
    assert [r.token_id for r in deleted] == [lookup_id]
    assert deleted[0].subject == state["principal"].subject


def test_delete_record_removes_an_expired_token(
    app_client: tuple[TestClient, dict],
) -> None:

    client, state = app_client
    _seed_expired(
        app.state.broker, principal_id=state["principal"].subject, lookup_id="old"
    )

    resp = client.delete("/v1/tokens/old/record", headers=_AUTH)

    assert resp.status_code == 200, resp.text
    assert "old" not in _listed_ids(client)


def test_delete_record_of_another_users_token_is_403_and_leaves_it(
    app_client: tuple[TestClient, dict], make_principal: Callable[..., object]
) -> None:
    client, state = app_client
    owner_principal = state["principal"]
    lookup_id = _mint(client, name="first-users").json()["lookup_id"]
    client.delete(f"/v1/tokens/{lookup_id}", headers=_AUTH)

    state["principal"] = make_principal(
        uid=99999, groups=["atlas"], subject="sub-other"
    )
    resp = client.delete(f"/v1/tokens/{lookup_id}/record", headers=_AUTH)
    assert resp.status_code == 403, resp.text

    state["principal"] = owner_principal
    assert lookup_id in _listed_ids(client)


def test_delete_record_unknown_lookup_id_404(
    app_client: tuple[TestClient, dict],
) -> None:
    client, _ = app_client
    resp = client.delete("/v1/tokens/does-not-exist/record", headers=_AUTH)
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "Unknown token"


def test_clear_inactive_deletes_only_the_callers_revoked_and_expired_rows(
    app_client: tuple[TestClient, dict],
    make_principal: Callable[..., object],
    audited: list[AuditRecord],
) -> None:

    client, state = app_client
    owner_principal = state["principal"]
    active = _mint(client, name="active").json()["lookup_id"]
    revoked = _mint(client, name="revoked").json()["lookup_id"]
    client.delete(f"/v1/tokens/{revoked}", headers=_AUTH)
    # Another principal's revoked row must survive the caller's clear.
    other_principal = make_principal(uid=99999, groups=["atlas"], subject="sub-other")
    state["principal"] = other_principal
    other = _mint(client, name="other-revoked").json()["lookup_id"]
    client.delete(f"/v1/tokens/{other}", headers=_AUTH)
    state["principal"] = owner_principal
    _seed_expired(
        app.state.broker, principal_id=owner_principal.subject, lookup_id="old"
    )

    resp = client.delete("/v1/tokens?inactive=true", headers=_AUTH)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"deleted": 2}
    assert _listed_ids(client) == {active}
    cleared = sorted(r.token_id for r in audited if r.action == "token.deleted")
    assert cleared == sorted(["old", revoked])
    state["principal"] = other_principal
    assert _listed_ids(client) == {other}


def test_clear_inactive_with_nothing_to_clear_returns_zero(
    app_client: tuple[TestClient, dict],
) -> None:
    client, _ = app_client
    _mint(client, name="active")

    resp = client.delete("/v1/tokens?inactive=true", headers=_AUTH)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"deleted": 0}


@pytest.mark.parametrize("query", ["", "?inactive=false"])
def test_bare_delete_on_the_collection_does_nothing(
    app_client: tuple[TestClient, dict], query: str
) -> None:
    client, _ = app_client
    lookup_id = _mint(client, name="revoked").json()["lookup_id"]
    client.delete(f"/v1/tokens/{lookup_id}", headers=_AUTH)

    resp = client.delete(f"/v1/tokens{query}", headers=_AUTH)

    assert resp.status_code == 422, resp.text
    assert lookup_id in _listed_ids(client)
