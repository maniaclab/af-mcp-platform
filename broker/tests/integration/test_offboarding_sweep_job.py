"""``af-mcp-broker offboarding sweep`` (issue #751): one pass built from the job's own settings, as the offboarding CronJob runs it.

Vault is the in-memory ``FakeVault``; Keycloak's token endpoint and Admin
REST API, and the oauth21-direct backend's revocation endpoint, are fakes on
the same mock transport. Every pass runs against the stores the broker
itself writes, seeded through their own APIs.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
import structlog.testing
from offboarding_support import (
    ALL_HELD,
    DAY,
    KV_PATHS,
    NOTHING_HELD,
    REVOCATION_ENDPOINT,
    holdings,
    seed_linked_user,
)
from vault_fakes import FakeVault, make_vault_kv

from af_mcp_broker.config import Settings
from af_mcp_broker.wiring import offboarding_job
from af_mcp_broker.wiring.offboarding_job import run_offboarding_sweep

if TYPE_CHECKING:
    from contextlib import AsyncExitStack
    from pathlib import Path

    from af_mcp_broker.vault_kv import VaultKV

KEYCLOAK = "https://keycloak.invalid"
REALM = f"{KEYCLOAK}/realms/connect"
ADMIN = f"{KEYCLOAK}/admin/realms/connect"
GONE_SINCE = f"{KV_PATHS.offboarding}/gone-since"
LEAVER = "sub-leaver"
STAYER = "sub-stayer"


class _World:
    """The fake Vault, the fake Keycloak (``disabled`` users and ``down``), and the revocation endpoint, behind one transport."""

    def __init__(self) -> None:
        self.vault = FakeVault()
        self.disabled: set[str] = set()
        self.keycloak_down = False
        self.revoked: list[str] = []

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url == REVOCATION_ENDPOINT:
            self.revoked.append(
                dict(httpx2.QueryParams(request.content.decode()))["token"]
            )
            return httpx2.Response(200, request=request)
        if url.startswith(KEYCLOAK):
            return self._keycloak(request, url)
        return self.vault.handle(request)

    def _keycloak(self, request: httpx2.Request, url: str) -> httpx2.Response:
        if self.keycloak_down:
            return httpx2.Response(503, request=request)
        if url == f"{REALM}/protocol/openid-connect/token":
            return httpx2.Response(
                200,
                json={"access_token": "admin-placeholder", "expires_in": 300},
                request=request,
            )
        subject = url.removeprefix(f"{ADMIN}/users/").split("/")[0]
        if url.endswith("/groups"):
            return httpx2.Response(
                200, json=[{"name": "af-users", "path": "/af-users"}], request=request
            )
        user: dict[str, Any] = {
            "id": subject,
            "enabled": subject not in self.disabled,
            "email": "",
        }
        return httpx2.Response(200, json=user, request=request)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, sa_token_path: Path) -> _World:
    """The offboarding job's environment, every outside service reached through one ``_World``."""
    env = {
        "OIDC_ISSUER": REALM,
        "KEYCLOAK_ADMIN_CLIENT_ID": "test-admin-client",
        "KEYCLOAK_ADMIN_CLIENT_SECRET": "test-admin-secret",
        "ACCESS_GROUPS": "af-users",
        "IDENTITY_PROVIDERS": json.dumps(
            [
                {
                    "type": "oauth21-direct",
                    "alias": "indico",
                    "targets": ["indico"],
                    "authorization_endpoint": "https://indico.invalid/oauth/authorize",
                    "token_endpoint": "https://indico.invalid/oauth/token",
                    "revocation_endpoint": REVOCATION_ENDPOINT,
                    "issuer": "https://indico.invalid",
                },
                {
                    "type": "x509",
                    "alias": "x509",
                    "targets": ["ami"],
                    "service_url": "https://voms-token-service.invalid",
                    "voms": "atlas",
                },
                {
                    "type": "x509",
                    "alias": "x509-cms",
                    "targets": ["cms-ami"],
                    "service_url": "https://voms-token-service.invalid",
                    "voms": "cms",
                },
                {
                    "type": "krb5-token",
                    "alias": "krb5",
                    "targets": ["krb5-backend"],
                    "service_url": "https://krb5-token-service.invalid",
                },
                {
                    "type": "servicex-token",
                    "alias": "servicex",
                    "targets": ["servicex"],
                    "service_url": "https://servicex-token-service.invalid",
                },
            ]
        ),
        "OAUTH21_CLIENT_ID": "https://mcp.example.com/.well-known/cimd",
        "TOKEN_STORE_BACKEND": "vault",
        "TOKEN_REGISTRY_BACKEND": "vault",
        "PRINCIPAL_CACHE_BACKEND": "vault",
        "VAULT_ADDR": "https://vault.invalid",
        "VAULT_KV_ROOT": "mcp",
        "VAULT_AUTH_ROLE": "af-mcp-broker",
        "VAULT_SA_TOKEN_PATH": str(sa_token_path),
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    world = _World()

    def _client(stack: AsyncExitStack) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(world.handle))

    monkeypatch.setattr(offboarding_job, "build_http_client", _client)
    return world


@pytest.fixture
async def vault_kv(world: _World, sa_token_path: Path) -> VaultKV:
    vault_kv = make_vault_kv(world.vault, sa_token_path)
    await seed_linked_user(vault_kv, LEAVER)
    await seed_linked_user(vault_kv, STAYER)
    return vault_kv


def _gone_since(world: _World) -> dict[str, float]:
    entry = world.vault.entries.get(GONE_SINCE)
    return entry["data"] if entry is not None else {}


async def test_a_departed_user_is_removed_after_the_window_and_kept_before(
    world: _World, vault_kv: VaultKV, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OFFBOARDING_DRY_RUN", "false")
    world.disabled.add(LEAVER)

    # The first run starts the window and removes nothing.
    assert await run_offboarding_sweep(Settings(_env_file=None)) == 0
    assert await holdings(vault_kv, LEAVER) == ALL_HELD
    started = _gone_since(world)[LEAVER]

    # Thirteen days in: still kept.
    world.vault.entries[GONE_SINCE]["data"][LEAVER] = started - 13 * DAY
    assert await run_offboarding_sweep(Settings(_env_file=None)) == 0
    assert await holdings(vault_kv, LEAVER) == ALL_HELD

    # Fourteen days in: everything the user held is gone, upstream included,
    # and so is the principal cache's copy of their email, groups and POSIX
    # identity.
    world.vault.entries[GONE_SINCE]["data"][LEAVER] = started - 14 * DAY
    with structlog.testing.capture_logs() as logs:
        assert await run_offboarding_sweep(Settings(_env_file=None)) == 0

    assert await holdings(vault_kv, LEAVER) == NOTHING_HELD
    assert await holdings(vault_kv, STAYER) == ALL_HELD
    assert world.revoked == ["refresh-placeholder"]
    assert _gone_since(world) == {}
    [completed] = [e for e in logs if e["event"] == "offboarding.completed"]
    assert completed["removed"] == 1
    assert completed["dry_run"] is False
    assert completed["grace_days"] == 14


async def test_the_default_is_a_dry_run(world: _World, vault_kv: VaultKV) -> None:
    world.disabled.add(LEAVER)
    world.vault.entries[GONE_SINCE] = {"data": {LEAVER: 0.0}, "version": 1}

    with structlog.testing.capture_logs() as logs:
        assert await run_offboarding_sweep(Settings(_env_file=None)) == 0

    assert await holdings(vault_kv, LEAVER) == ALL_HELD
    assert world.revoked == []
    [planned] = [e for e in logs if e["event"] == "offboarding.removal_planned"]
    assert planned["subject"] == LEAVER


async def test_a_keycloak_outage_removes_no_one(
    world: _World, vault_kv: VaultKV, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OFFBOARDING_DRY_RUN", "false")
    world.keycloak_down = True
    world.vault.entries[GONE_SINCE] = {
        "data": {LEAVER: 0.0, STAYER: 0.0},
        "version": 1,
    }

    assert await run_offboarding_sweep(Settings(_env_file=None)) == 0

    assert await holdings(vault_kv, LEAVER) == ALL_HELD
    assert await holdings(vault_kv, STAYER) == ALL_HELD
    assert _gone_since(world) == {LEAVER: 0.0, STAYER: 0.0}


async def test_an_unreachable_vault_fails_the_run(
    world: _World, vault_kv: VaultKV
) -> None:
    world.vault.kv_status = 503

    with structlog.testing.capture_logs() as logs:
        assert await run_offboarding_sweep(Settings(_env_file=None)) == 1

    [failed] = [e for e in logs if e["event"] == "offboarding.failed"]
    assert failed["log_level"] == "error"


async def test_a_failed_removal_fails_the_run(
    world: _World, vault_kv: VaultKV, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CronJob's history shows the failure; the next run retries the subject."""
    monkeypatch.setenv("OFFBOARDING_DRY_RUN", "false")
    world.disabled.add(LEAVER)
    world.vault.entries[GONE_SINCE] = {"data": {LEAVER: 0.0}, "version": 1}
    real_handle = world.vault.handle

    def _refuse_x509_delete(request: httpx2.Request) -> httpx2.Response:
        if request.method == "DELETE" and "/x509/" in request.url.path:
            return httpx2.Response(403, json={"errors": []}, request=request)
        return real_handle(request)

    monkeypatch.setattr(world.vault, "handle", _refuse_x509_delete)

    assert await run_offboarding_sweep(Settings(_env_file=None)) == 1
    assert _gone_since(world) == {LEAVER: 0.0}


@pytest.mark.parametrize(
    ("unset", "reason"),
    [
        (
            (
                "VAULT_ADDR",
                "TOKEN_STORE_BACKEND",
                "TOKEN_REGISTRY_BACKEND",
                "PRINCIPAL_CACHE_BACKEND",
            ),
            "vault_not_configured",
        ),
        (("KEYCLOAK_ADMIN_CLIENT_SECRET",), "directory_not_configured"),
    ],
    ids=["no-vault", "no-directory"],
)
async def test_a_job_without_its_stores_or_directory_is_refused(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    unset: tuple[str, ...],
    reason: str,
) -> None:
    monkeypatch.setenv("IDENTITY_PROVIDERS", "[]")
    for name in unset:
        monkeypatch.delenv(name)

    with structlog.testing.capture_logs() as logs:
        assert await run_offboarding_sweep(Settings(_env_file=None)) == 2

    [refused] = [e for e in logs if e["event"] == "offboarding.refused"]
    assert refused["reason"] == reason
    assert refused["log_level"] == "error"


async def test_a_principal_cache_kept_in_memory_is_skipped(
    world: _World, vault_kv: VaultKV, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The broker replicas' in-memory principal cache is out of the job's reach; the Vault one is untouched by its absence."""
    monkeypatch.setenv("OFFBOARDING_DRY_RUN", "false")
    monkeypatch.setenv("PRINCIPAL_CACHE_BACKEND", "in_memory")
    world.disabled.add(LEAVER)
    world.vault.entries[GONE_SINCE] = {"data": {LEAVER: 0.0}, "version": 1}

    with structlog.testing.capture_logs() as logs:
        assert await run_offboarding_sweep(Settings(_env_file=None)) == 0

    assert await holdings(vault_kv, LEAVER) == {
        **NOTHING_HELD,
        "principal_cache": True,
    }
    skipped = [e for e in logs if e["event"] == "offboarding.store_skipped"]
    assert {e["store"] for e in skipped} == {"principal-cache"}
    [removed] = [e for e in logs if e["event"] == "offboarding.removed"]
    assert "principal-cache" not in removed["stores"]
