"""Every Vault KV path builder refuses a segment that could address another record.

A subject, alias or PAT lookup id is interpolated into a KV path; one carrying
``/`` or ``..`` would read or overwrite a different record. The stores below
must refuse such a segment before any request reaches Vault.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from vault_fakes import FakeVault, make_vault_kv

from af_mcp_broker.client_authorizations import VaultClientAuthorizationBackend
from af_mcp_broker.credentials.krb5_vault import Krb5VaultStore
from af_mcp_broker.credentials.servicex_vault import VaultServiceXStore
from af_mcp_broker.credentials.vault import VaultTokenStore
from af_mcp_broker.credentials.x509_vault import VaultX509Store
from af_mcp_broker.pat import mint_pat, parse_pat
from af_mcp_broker.principal_cache import VaultPrincipalCacheBackend
from af_mcp_broker.token_registry import VaultTokenRegistryBackend
from af_mcp_broker.vault_kv import VaultPathSegmentError, kv_path_segment

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from af_mcp_broker.vault_kv import VaultKV

_BAD_SEGMENTS = [
    pytest.param("", id="empty"),
    pytest.param(".", id="dot"),
    pytest.param("..", id="dotdot"),
    pytest.param("a..b", id="embedded_dotdot"),
    pytest.param("../other", id="traversal"),
    pytest.param("a/b", id="slash"),
    pytest.param("a b", id="space"),
    pytest.param("a%2fb", id="percent_encoded_slash"),
    pytest.param("a\nb", id="newline"),
    pytest.param("a?b", id="query"),
]


@pytest.mark.parametrize(
    "segment",
    [
        # A Keycloak subject is a UUID ...
        "3f1c2a8e-5b7d-4c1e-9f0a-2b6d8e4c7a19",
        # ... or f:<storage provider id>:<external id> for a federated user
        # the realm does not import.
        "f:6c1d2e3f-0a1b-4c2d-8e9f-0a1b2c3d4e5f:alice",
        # identity-provider aliases and PAT lookup ids
        "atlas-oidc",
        "x509_example",
        "rucio-mcp.atlas",
        "0123456789abcdef0123456789abcdef",
        "user@example.org",
    ],
)
def test_safe_segment_is_returned_unchanged(segment: str) -> None:
    assert kv_path_segment(segment) == segment


@pytest.mark.parametrize("segment", _BAD_SEGMENTS)
def test_unsafe_segment_is_refused(segment: str) -> None:
    with pytest.raises(VaultPathSegmentError, match="Vault KV path segment"):
        kv_path_segment(segment)


def _store_calls(vault_kv: VaultKV) -> dict[str, Callable[[str], Awaitable[Any]]]:
    token_store = VaultTokenStore(vault_kv=vault_kv, kv_path_prefix="mcp/tokens")
    krb5 = Krb5VaultStore(vault_kv=vault_kv, kv_path_prefix="mcp/krb5")
    servicex = VaultServiceXStore(vault_kv=vault_kv, kv_path_prefix="mcp/servicex")
    x509 = VaultX509Store(vault_kv=vault_kv, kv_path_prefix="mcp/x509", alias="x509")
    principals = VaultPrincipalCacheBackend(
        vault_kv=vault_kv, kv_path_prefix="mcp/principals"
    )
    registry = VaultTokenRegistryBackend(
        vault_kv=vault_kv, kv_path_prefix="mcp/token-registry"
    )
    approvals = VaultClientAuthorizationBackend(
        vault_kv=vault_kv, kv_path_prefix="mcp/client-authorizations"
    )
    return {
        "oauth_subject": lambda seg: token_store.get(seg, "atlas-oidc"),
        "oauth_alias": lambda seg: token_store.get("sub-abc", seg),
        "krb5": krb5.get_link,
        "servicex": servicex.get_link,
        "x509": x509.get,
        "principal_cache": principals.get,
        "token_registry_principal": registry.list_for_principal,
        "token_registry_owner": registry.owner_principal_id,
        "client_authorizations": approvals.list_for_subject,
    }


_STORE_CALL_NAMES = [
    "oauth_subject",
    "oauth_alias",
    "krb5",
    "servicex",
    "x509",
    "principal_cache",
    "token_registry_principal",
    "token_registry_owner",
    "client_authorizations",
]


@pytest.mark.parametrize("call", _STORE_CALL_NAMES)
@pytest.mark.parametrize("segment", ["../other", "a/b", ""])
async def test_store_refuses_an_unsafe_segment_before_reaching_vault(
    sa_token_path: Path, call: str, segment: str
) -> None:
    fake = FakeVault()
    calls = _store_calls(make_vault_kv(fake, sa_token_path))

    with pytest.raises(VaultPathSegmentError):
        await calls[call](segment)

    assert fake.login_calls == []


def test_parse_pat_refuses_a_lookup_id_that_is_not_a_minted_one() -> None:
    """A bearer string is untrusted input: a lookup id that ``mint_pat`` could
    not have produced is a malformed PAT (a 401), never a Vault path."""
    _plaintext, lookup_id, _hash = mint_pat()

    assert parse_pat(f"mcp_pat_{lookup_id}_secret") == (lookup_id, "secret")
    assert parse_pat("mcp_pat_..%2Fby-principal%2Fsub_secret") is None
    assert parse_pat("mcp_pat_../by-principal/sub_secret") is None
