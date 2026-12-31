"""Tests for the stored MCP client approvals (``client_authorizations.py``), parametrized across the in-memory and Vault backends."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from vault_fakes import FakeVault, make_vault_kv

from af_mcp_broker.client_authorizations import (
    ClientAuthorization,
    ClientAuthorizationBackend,
    InMemoryClientAuthorizationBackend,
    VaultClientAuthorizationBackend,
    build_client_authorization_backend,
)
from af_mcp_broker.config import Settings
from af_mcp_broker.vault_kv import VaultConnections

if TYPE_CHECKING:
    from pathlib import Path

CLIENT_A = "https://client-a.example/.well-known/oauth-client"
CLIENT_B = "https://client-b.example/metadata.json"


def _authorization(**overrides: Any) -> ClientAuthorization:
    defaults: dict[str, Any] = {
        "subject": "kc-subject-1",
        "client_id": CLIENT_A,
        "client_name": "Client A",
        "permissions": frozenset({"read_data", "submit_jobs"}),
        "expires_in_days": 30,
        "approved_at": 1_800_000_000.0,
    }
    defaults.update(overrides)
    return ClientAuthorization(**defaults)


@pytest.fixture(params=["in_memory", "vault"])
def backend(
    request: pytest.FixtureRequest, sa_token_path: Path
) -> ClientAuthorizationBackend:
    if request.param == "in_memory":
        return InMemoryClientAuthorizationBackend()
    return VaultClientAuthorizationBackend(
        vault_kv=make_vault_kv(FakeVault(), sa_token_path),
        kv_path_prefix="mcp/client-authorizations",
    )


async def test_get_is_none_before_any_approval(
    backend: ClientAuthorizationBackend,
) -> None:
    assert await backend.get("kc-subject-1", CLIENT_A) is None


async def test_put_then_get_round_trips(backend: ClientAuthorizationBackend) -> None:
    authorization = _authorization()

    await backend.put(authorization)

    assert await backend.get("kc-subject-1", CLIENT_A) == authorization


async def test_client_name_none_round_trips(
    backend: ClientAuthorizationBackend,
) -> None:
    authorization = _authorization(client_name=None)

    await backend.put(authorization)

    assert await backend.get("kc-subject-1", CLIENT_A) == authorization


async def test_repeat_approval_overwrites(backend: ClientAuthorizationBackend) -> None:
    await backend.put(_authorization())
    repeat = _authorization(
        permissions=frozenset({"read_data"}),
        expires_in_days=7,
        approved_at=1_800_000_100.0,
    )

    await backend.put(repeat)

    assert await backend.get("kc-subject-1", CLIENT_A) == repeat
    assert await backend.list_for_subject("kc-subject-1") == [repeat]


async def test_list_is_scoped_to_the_subject_and_newest_first(
    backend: ClientAuthorizationBackend,
) -> None:
    older = _authorization(client_id=CLIENT_A, approved_at=1_800_000_000.0)
    newer = _authorization(client_id=CLIENT_B, approved_at=1_800_000_500.0)
    other_user = _authorization(subject="kc-subject-2")
    for authorization in (older, newer, other_user):
        await backend.put(authorization)

    assert await backend.list_for_subject("kc-subject-1") == [newer, older]
    assert await backend.list_for_subject("kc-subject-2") == [other_user]
    assert await backend.list_for_subject("kc-subject-3") == []


async def test_delete_removes_only_that_client(
    backend: ClientAuthorizationBackend,
) -> None:
    await backend.put(_authorization(client_id=CLIENT_A))
    await backend.put(_authorization(client_id=CLIENT_B))

    assert await backend.delete("kc-subject-1", CLIENT_A) is True

    assert await backend.get("kc-subject-1", CLIENT_A) is None
    assert await backend.get("kc-subject-1", CLIENT_B) is not None


async def test_delete_of_an_unknown_approval_is_false(
    backend: ClientAuthorizationBackend,
) -> None:
    assert await backend.delete("kc-subject-1", CLIENT_A) is False


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, InMemoryClientAuthorizationBackend),
        (
            {
                "token_registry_backend": "vault",
                "vault_addr": "https://vault.invalid",
                "vault_auth_role": "af-mcp-broker",
                "vault_kv_root": "af-mcp",
            },
            VaultClientAuthorizationBackend,
        ),
    ],
    ids=["in_memory", "vault"],
)
def test_backend_follows_the_token_registry_selection(
    env: dict[str, str], expected: type[ClientAuthorizationBackend]
) -> None:
    settings = Settings(oidc_issuer="https://keycloak.test/realms/connect", **env)

    backend = build_client_authorization_backend(
        settings, VaultConnections(httpx2.AsyncClient())
    )

    assert isinstance(backend, expected)
