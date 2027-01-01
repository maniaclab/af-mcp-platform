"""Shared fixtures of the offboarding sweep tests: what a linked user holds in each Vault store, written through the stores' own APIs.

Every path is under the KV root ``mcp`` on the ``FakeVault`` (``vault_fakes``),
the layout ``VaultKvPaths(root="mcp")`` derives.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from pydantic import SecretStr

from af_mcp_broker.client_authorizations import (
    ClientAuthorization,
    VaultClientAuthorizationBackend,
)
from af_mcp_broker.config import VaultKvPaths
from af_mcp_broker.credentials.krb5_vault import Krb5VaultStore
from af_mcp_broker.credentials.oauth21 import StoredOAuthCredential
from af_mcp_broker.credentials.servicex_vault import VaultServiceXStore
from af_mcp_broker.credentials.vault import VaultTokenStore
from af_mcp_broker.credentials.x509_vault import VaultX509Store
from af_mcp_broker.principal_cache import (
    PersistedPrincipalRecord,
    VaultPrincipalCacheBackend,
)
from af_mcp_broker.principal_directory import PrincipalAttributes
from af_mcp_broker.token_registry import TokenRecord, VaultTokenRegistryBackend

if TYPE_CHECKING:
    from af_mcp_broker.vault_kv import VaultKV

KV_PATHS = VaultKvPaths(root="mcp")
OAUTH21_ALIAS = "indico"
REVOCATION_ENDPOINT = "https://indico.invalid/oauth/revoke"
CLIENT_ID = "https://client.example/.well-known/oauth-client"
DAY = 24 * 60 * 60.0


async def seed_oauth21_link(
    vault_kv: VaultKV, subject: str, alias: str = OAUTH21_ALIAS
) -> None:
    """Give *subject* an oauth21-direct link under *alias*, its refresh token ``refresh-placeholder``."""
    await VaultTokenStore(vault_kv=vault_kv, kv_path_prefix=KV_PATHS.tokens).write_cas(
        subject,
        alias,
        StoredOAuthCredential(
            alias=alias,
            subject=subject,
            access_token=SecretStr("access-placeholder"),
            refresh_token=SecretStr("refresh-placeholder"),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            refresh_expires_at=None,
            scope=["read:legacy_api"],
            issuer="https://indico.invalid",
            token_endpoint="https://indico.invalid/oauth/token",
        ),
        None,
    )


async def seed_linked_user(vault_kv: VaultKV, subject: str) -> None:
    """Give *subject* a record in every store: an oauth21 link, x509, krb5 and ServiceX links, an active PAT, an MCP client approval and a principal-cache record."""
    await seed_oauth21_link(vault_kv, subject)
    await VaultX509Store(vault_kv=vault_kv, kv_path_prefix=KV_PATHS.x509).store_link(
        subject,
        passphrase=SecretStr("passphrase-placeholder"),
        unixname="someone",
        uid=1000,
        gid=1000,
    )
    await Krb5VaultStore(vault_kv=vault_kv, kv_path_prefix=KV_PATHS.krb5).store_link(
        subject, username="someone", keytab_b64=SecretStr("a2V5dGFi")
    )
    await VaultServiceXStore(
        vault_kv=vault_kv, kv_path_prefix=KV_PATHS.servicex
    ).store_link(subject, refresh_token=SecretStr("servicex-placeholder"))
    await VaultTokenRegistryBackend(
        vault_kv=vault_kv, kv_path_prefix=KV_PATHS.token_registry
    ).add(
        TokenRecord(
            lookup_id=f"lookup-{subject}",
            principal_id=subject,
            secret_hash="hash-placeholder",
            name="laptop",
            created_at=time.time(),
            expires_at=time.time() + 30 * DAY,
            revoked_at=None,
            last_used_at=None,
        )
    )
    await VaultClientAuthorizationBackend(
        vault_kv=vault_kv, kv_path_prefix=KV_PATHS.client_authorizations
    ).put(
        ClientAuthorization(
            subject=subject,
            client_id=CLIENT_ID,
            client_name="Client",
            permissions=frozenset({"read_data"}),
            expires_in_days=30,
            approved_at=time.time(),
        )
    )
    await seed_principal_cache_record(vault_kv, subject)


async def seed_principal_cache_record(vault_kv: VaultKV, subject: str) -> None:
    """Persist *subject*'s attributes in the principal cache, as a broker replica does on resolving them."""
    await VaultPrincipalCacheBackend(
        vault_kv=vault_kv, kv_path_prefix=KV_PATHS.principal_cache
    ).put(
        subject,
        PersistedPrincipalRecord(
            attributes=PrincipalAttributes(
                uid=1000,
                gid=1000,
                unixname="someone",
                groups=["af-users"],
                email="someone@example.org",
                display_name="Some One",
            ),
            resolved_at=time.time(),
        ),
    )


async def holdings(vault_kv: VaultKV, subject: str) -> dict[str, bool]:
    """Report, store by store, whether *subject* still holds something there (a PAT counts only while active)."""
    registry = VaultTokenRegistryBackend(
        vault_kv=vault_kv, kv_path_prefix=KV_PATHS.token_registry
    )
    approvals = VaultClientAuthorizationBackend(
        vault_kv=vault_kv, kv_path_prefix=KV_PATHS.client_authorizations
    )
    tokens = VaultTokenStore(vault_kv=vault_kv, kv_path_prefix=KV_PATHS.tokens)
    now = time.time()
    return {
        "tokens": await tokens.get(subject, OAUTH21_ALIAS) is not None,
        "x509": await VaultX509Store(
            vault_kv=vault_kv, kv_path_prefix=KV_PATHS.x509
        ).get(subject)
        is not None,
        "krb5": await Krb5VaultStore(
            vault_kv=vault_kv, kv_path_prefix=KV_PATHS.krb5
        ).get_link(subject)
        is not None,
        "servicex": await VaultServiceXStore(
            vault_kv=vault_kv, kv_path_prefix=KV_PATHS.servicex
        ).get_link(subject)
        is not None,
        "pats": any(
            r.is_active(now) for r in await registry.list_for_principal(subject)
        ),
        "approvals": bool(await approvals.list_for_subject(subject)),
        "principal_cache": await VaultPrincipalCacheBackend(
            vault_kv=vault_kv, kv_path_prefix=KV_PATHS.principal_cache
        ).get(subject)
        is not None,
    }


ALL_HELD = {
    "tokens": True,
    "x509": True,
    "krb5": True,
    "servicex": True,
    "pats": True,
    "approvals": True,
    "principal_cache": True,
}
NOTHING_HELD = dict.fromkeys(ALL_HELD, False)
