"""``af-mcp-broker credmon sync`` (issue #663): one credmon cycle built from the broker's own settings, as the credmon-sync CronJob runs it, and the exit code it reports.

Vault is the in-memory ``FakeVault``; it holds no linked user, so the cycle
never calls htcondor-api. What is under test is the wiring (every subsystem
the storer needs is built from ``Settings`` alone), the shared lease and the
status record the admin page reads.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
import structlog.testing
from conftest import SHIPPED_POLICY
from vault_fakes import FakeVault

from af_mcp_broker.config import Settings
from af_mcp_broker.wiring import credmon_job
from af_mcp_broker.wiring.credmon_job import run_credmon_sync

if TYPE_CHECKING:
    from contextlib import AsyncExitStack
    from pathlib import Path

    from af_mcp_broker.credmon.sync import CredmonSyncService

# One krb5 backend, the kind credmon stores here.
_SERVICES_YAML = (
    "services:\n"
    "  - name: krb5-backend\n"
    "    prefix: krb5b\n"
    "    url: http://krb5-backend.invalid/mcp\n"
    "    auth_type: krb5\n"
    "    required_permission: read_data\n"
)
_STATUS = "mcp/credmon/status"
_LEASE = "mcp/credmon/lease"


@pytest.fixture
def fake_vault(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    broker_signing_key_file: Path,
    sa_token_path: Path,
) -> FakeVault:
    """The broker's environment with credmon on for krb5, its Vault and htcondor-api reached only through a FakeVault."""
    token_file = tmp_path / "credmon-htcondor-api-token"
    token_file.write_text("storer-idtoken\n")
    services_file = tmp_path / "services.yaml"
    services_file.write_text(_SERVICES_YAML)
    env = {
        "POLICY_FILE": str(SHIPPED_POLICY),
        "SERVICES_FILE": str(services_file),
        "OIDC_ISSUER": "https://keycloak.invalid/realms/connect",
        "KEYCLOAK_ADMIN_CLIENT_ID": "test-admin-client",
        "KEYCLOAK_ADMIN_CLIENT_SECRET": "test-admin-secret",
        "BROKER_PUBLIC_ORIGIN": "https://mcp.example.com",
        "BROKER_SIGNING_KEY_FILE": str(broker_signing_key_file),
        "IDENTITY_PROVIDERS": json.dumps(
            [
                {
                    "type": "krb5-token",
                    "alias": "krb5",
                    "display_name": "CERN Kerberos ticket",
                    "targets": ["krb5-backend"],
                    "service_url": "http://krb5-token-service.invalid",
                }
            ]
        ),
        "VAULT_ADDR": "https://vault.invalid",
        "VAULT_KV_ROOT": "mcp",
        "VAULT_AUTH_ROLE": "af-mcp-broker",
        "VAULT_SA_TOKEN_PATH": str(sa_token_path),
        "CREDMON_ENABLED": "true",
        "CREDMON_HTCONDOR_API_URL": "https://htcondor-api.invalid",
        "CREDMON_HTCONDOR_API_TOKEN_FILE": str(token_file),
        "CREDMON_USER_DOMAIN": "af.example.org",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    fake = FakeVault()

    def _client(stack: AsyncExitStack) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(fake.handle))

    monkeypatch.setattr(credmon_job, "build_http_client", _client)
    return fake


async def test_a_run_syncs_once_and_writes_the_status_record(
    fake_vault: FakeVault,
) -> None:
    with structlog.testing.capture_logs() as logs:
        assert await run_credmon_sync(Settings(_env_file=None)) == 0

    status = fake_vault.entries[_STATUS]["data"]
    assert status["outcome"] == "success"
    assert status["trigger"] == "timer"
    assert "credmon_sync.completed" in [e["event"] for e in logs]
    # The lease is given back as soon as the cycle ends, so a manual run is
    # not refused while nothing runs.
    lease = fake_vault.entries[_LEASE]["data"]
    assert lease["expires_at"] <= status["finished_at"] + 1


async def test_a_run_needs_none_of_the_server_s_linking_settings(
    fake_vault: FakeVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #753: the storer asks only the credmon kinds' providers whether a user is linked, so an oauth21-direct entry's client secret, the state key and the CIMD client id stay out of the job's environment."""
    entries = json.loads(Settings(_env_file=None).model_dump_json())[
        "identity_providers"
    ]
    monkeypatch.setenv(
        "IDENTITY_PROVIDERS",
        json.dumps(
            [
                *entries,
                {
                    "type": "oauth21-direct",
                    "alias": "hub",
                    "targets": [],
                    "authorization_endpoint": "https://hub.invalid/authorize",
                    "token_endpoint": "https://hub.invalid/token",
                    "issuer": "https://hub.invalid",
                    "client_id": "hub-client",
                    "confidential": True,
                },
            ]
        ),
    )
    for name in ("OAUTH21_CLIENT_SECRET_HUB", "BROKER_STATE_KEY", "OAUTH21_CLIENT_ID"):
        monkeypatch.delenv(name, raising=False)

    assert await run_credmon_sync(Settings(_env_file=None)) == 0
    assert fake_vault.entries[_STATUS]["data"]["outcome"] == "success"


async def test_a_run_while_another_holds_the_lease_is_skipped(
    fake_vault: FakeVault,
) -> None:
    fake_vault.entries[_LEASE] = {
        "data": {"holder": "broker-pod-a:1", "expires_at": 1e12},
        "version": 1,
    }

    with structlog.testing.capture_logs() as logs:
        assert await run_credmon_sync(Settings(_env_file=None)) == 0

    assert _STATUS not in fake_vault.entries
    [skipped] = [e for e in logs if e["event"] == "credmon_sync.skipped"]
    assert skipped["reason"] == "lease_held"
    assert skipped["log_level"] == "info"


async def test_an_unreachable_vault_fails_the_run(fake_vault: FakeVault) -> None:
    fake_vault.kv_status = 503

    with structlog.testing.capture_logs() as logs:
        assert await run_credmon_sync(Settings(_env_file=None)) == 1

    [failed] = [e for e in logs if e["event"] == "credmon_sync.failed"]
    assert failed["log_level"] == "error"
    assert failed["exc_info"] is True


async def test_credmon_off_is_refused() -> None:
    with structlog.testing.capture_logs() as logs:
        assert await run_credmon_sync(Settings(_env_file=None)) == 2

    [refused] = [e for e in logs if e["event"] == "credmon_sync.refused"]
    assert refused["reason"] == "credmon_disabled"
    assert refused["log_level"] == "error"


class _Service:
    def __init__(self, status: dict[str, Any] | None) -> None:
        self.status = status
        self.triggers: list[str] = []

    async def run(self, trigger: str) -> dict[str, Any] | None:
        self.triggers.append(trigger)
        return self.status


@pytest.mark.parametrize(
    ("outcome", "code"), [("success", 0), ("partial", 0), ("failed", 1)]
)
async def test_the_exit_code_follows_the_cycle_s_outcome(
    fake_vault: FakeVault,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    code: int,
) -> None:
    """A failed cycle fails the Job, so the CronJob's history shows it."""
    service = _Service({"outcome": outcome})

    async def _build(settings: Settings, stack: AsyncExitStack) -> CredmonSyncService:
        return service  # type: ignore[return-value]

    monkeypatch.setattr(credmon_job, "_build_credmon_sync", _build)

    assert await run_credmon_sync(Settings(_env_file=None)) == code
    assert service.triggers == ["timer"]
