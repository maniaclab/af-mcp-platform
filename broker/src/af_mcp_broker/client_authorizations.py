"""Durable storage for the MCP clients a user has approved on the consent screen.

The MCP OAuth bootstrap (``api/mcp_oauth.py``) mints a PAT for a client only
after the user approves it on the portal's consent page. Each approval is
kept here, keyed by ``(subject, client_id)``, so the consent screen can show
the previous choice on a repeat, the portal can list "Connected apps", and
revoking an app can find its PATs. A repeat approval overwrites the record.

The backend follows the token registry's selection
(``settings.token_registry_backend``): an approval is PAT metadata, so it
lives wherever the PATs it describes live.

* ``InMemoryClientAuthorizationBackend`` -- single-replica, lost on restart.
* ``VaultClientAuthorizationBackend`` -- KV-v2 under
  ``{kv_path_prefix}/by-principal/{subject}``, one entry per subject mapping
  ``client_id`` to the approval, written with CAS like the token registry's
  by-principal entries.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, assert_never

from af_mcp_broker.config import InMemoryBackendConfig, VaultBackendConfig
from af_mcp_broker.constants import MAX_CAS_RETRIES
from af_mcp_broker.vault_kv import CasConflictError, VaultError, kv_path_segment

if TYPE_CHECKING:
    from collections.abc import Iterable

    from af_mcp_broker.config import Settings
    from af_mcp_broker.vault_kv import VaultConnections, VaultKV


@dataclass(frozen=True)
class ClientAuthorization:
    """One user's approval of one MCP client.

    ``client_id`` is the client's full CIMD URL. ``client_name`` is the name
    the client declared about itself at approval time (None when its
    document had none); it is never verified. ``permissions`` and
    ``expires_in_days`` are what the user chose: every PAT minted from this
    approval is a permission PAT with that grant and lifetime.
    """

    subject: str
    client_id: str
    client_name: str | None
    permissions: frozenset[str]
    expires_in_days: int
    approved_at: float


class ClientAuthorizationBackend(ABC):
    """Per-subject storage of ``ClientAuthorization`` records."""

    @abstractmethod
    async def put(self, authorization: ClientAuthorization) -> None:
        """Store *authorization*, replacing any earlier approval of the same client by the same subject."""

    @abstractmethod
    async def get(self, subject: str, client_id: str) -> ClientAuthorization | None:
        """Return *subject*'s approval of *client_id*, or None."""

    @abstractmethod
    async def list_for_subject(self, subject: str) -> list[ClientAuthorization]:
        """Return every approval *subject* holds, newest ``approved_at`` first."""

    @abstractmethod
    async def delete(self, subject: str, client_id: str) -> bool:
        """Remove *subject*'s approval of *client_id*; return whether one existed."""


class InMemoryClientAuthorizationBackend(ClientAuthorizationBackend):
    """Process-local, single-replica ``ClientAuthorizationBackend``; lost on restart."""

    def __init__(self) -> None:
        self._by_subject: dict[str, dict[str, ClientAuthorization]] = {}
        self._lock = asyncio.Lock()

    async def put(self, authorization: ClientAuthorization) -> None:
        async with self._lock:
            self._by_subject.setdefault(authorization.subject, {})[
                authorization.client_id
            ] = authorization

    async def get(self, subject: str, client_id: str) -> ClientAuthorization | None:
        return self._by_subject.get(subject, {}).get(client_id)

    async def list_for_subject(self, subject: str) -> list[ClientAuthorization]:
        return _newest_first(self._by_subject.get(subject, {}).values())

    async def delete(self, subject: str, client_id: str) -> bool:
        async with self._lock:
            return self._by_subject.get(subject, {}).pop(client_id, None) is not None


def _newest_first(
    authorizations: Iterable[ClientAuthorization],
) -> list[ClientAuthorization]:
    return sorted(authorizations, key=lambda a: a.approved_at, reverse=True)


def _to_fields(authorization: ClientAuthorization) -> dict[str, Any]:
    return {
        "subject": authorization.subject,
        "client_id": authorization.client_id,
        "client_name": authorization.client_name,
        # Sorted for a stable on-disk representation.
        "permissions": sorted(authorization.permissions),
        "expires_in_days": authorization.expires_in_days,
        "approved_at": authorization.approved_at,
    }


def _from_fields(fields: dict[str, Any]) -> ClientAuthorization:
    return ClientAuthorization(
        subject=fields["subject"],
        client_id=fields["client_id"],
        client_name=fields.get("client_name"),
        permissions=frozenset(fields["permissions"]),
        expires_in_days=int(fields["expires_in_days"]),
        approved_at=float(fields["approved_at"]),
    )


class VaultClientAuthorizationBackend(ClientAuthorizationBackend):
    """``ClientAuthorizationBackend`` on Vault/OpenBao KV-v2, one CAS-written entry per subject."""

    def __init__(self, *, vault_kv: VaultKV, kv_path_prefix: str) -> None:
        self._vault_kv = vault_kv
        self._kv_path_prefix = kv_path_prefix.strip("/")

    def _subject_path(self, subject: str) -> str:
        return f"{self._kv_path_prefix}/by-principal/{kv_path_segment(subject)}"

    async def _entry(self, subject: str) -> dict[str, Any]:
        current = await self._vault_kv.get(self._subject_path(subject))
        return current[0] if current is not None else {}

    async def put(self, authorization: ClientAuthorization) -> None:
        path = self._subject_path(authorization.subject)
        for _attempt in range(MAX_CAS_RETRIES):
            current = await self._vault_kv.get(path)
            data, version = current if current is not None else ({}, None)
            data = dict(data)
            data[authorization.client_id] = _to_fields(authorization)
            try:
                await self._vault_kv.write_cas(path, data, version)
            except CasConflictError:
                continue
            return
        raise VaultError(
            f"put(): exceeded retry budget for subject={authorization.subject!r}"
        )

    async def get(self, subject: str, client_id: str) -> ClientAuthorization | None:
        fields = (await self._entry(subject)).get(client_id)
        return _from_fields(fields) if fields is not None else None

    async def list_for_subject(self, subject: str) -> list[ClientAuthorization]:
        return _newest_first(
            _from_fields(fields) for fields in (await self._entry(subject)).values()
        )

    async def delete(self, subject: str, client_id: str) -> bool:
        path = self._subject_path(subject)
        for _attempt in range(MAX_CAS_RETRIES):
            current = await self._vault_kv.get(path)
            if current is None:
                return False
            data, version = current
            if client_id not in data:
                return False
            remaining = {k: v for k, v in data.items() if k != client_id}
            try:
                await self._vault_kv.write_cas(path, remaining, version)
            except CasConflictError:
                continue
            return True
        raise VaultError(f"delete(): exceeded retry budget for subject={subject!r}")


def build_client_authorization_backend(
    settings: Settings, vaults: VaultConnections
) -> ClientAuthorizationBackend:
    """Build the backend the token registry's selection (``settings.token_registry_backend``) names."""
    backend = settings.token_registry
    match backend:
        case InMemoryBackendConfig():
            return InMemoryClientAuthorizationBackend()
        case VaultBackendConfig(vault=vault):
            return VaultClientAuthorizationBackend(
                vault_kv=vaults.connect(vault),
                kv_path_prefix=settings.vault_kv_paths.client_authorizations,
            )
        case _:
            assert_never(backend)
