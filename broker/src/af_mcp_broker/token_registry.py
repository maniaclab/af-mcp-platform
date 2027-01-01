"""Durable storage for broker-issued identity PAT metadata (issue #115, adapted for #144 step 2a).

Built for the manual bearer-token bootstrap of issue #24/#116 and *adapted*
-- not replaced -- for identity PATs (issue #144): the storage contract
(ABC, Vault-backed with an in-memory fallback, revocation, and a sweep) is
the shape that bootstrap needed, and the record it stores is "a PAT's
lookup_id + secret hash + owning principal" -- see ``TokenRecord`` below.

This is the **PAT store** in #144's three-concern split (PAT store /
principal cache / permission engine): it answers "who is this token?" --
identity and metadata only. It carries no groups and no authorization data
whatsoever -- that is deliberately the principal cache's job
(``principal_cache.py``), keyed by principal id rather than by token, so
rotating or revoking a PAT never disturbs a user's cached authorization and
group changes propagate once per user rather than once per token. The one
deliberate exception (issue #144 step 4) is ``TokenRecord.permission_grant``:
an optional, static *restriction* a permission PAT carries on top of that --
never a source of authority by itself, and never consulted instead of the
principal cache's current groups. See that field's docstring and
``pat_auth._resolve_authority``/``authorization.get_principal_permissions``
for where and how it's applied.

``TokenRegistryBackend`` is the storage contract two implementations satisfy:

* ``InMemoryTokenRegistryBackend`` -- single-replica, lost on restart. Local-
  dev fallback, selected the same way ``credentials.oauth21.InMemoryTokenStore``
  is (``settings.token_registry_backend == "in_memory"``, the default).
* ``VaultTokenRegistryBackend`` -- persists to Vault/OpenBao KV-v2, via the
  same shared ``VaultKV`` transport client (``vault_kv.py``)
  ``credentials/vault.py``'s ``VaultTokenStore`` holds (Kubernetes auth,
  re-authenticating from the pod's ServiceAccount JWT rather than holding a
  long-lived Vault credential of its own). The two stores persist unrelated
  payload shapes under different KV prefixes, so each keeps its own path
  layout, record (de)serialization, and CAS retry loop -- only the
  transport (auth + the four KV verbs) is shared.

Vault KV-v2 layout, all under ``{kv_mount}/data/{kv_path_prefix}/...``:

* ``by-principal/{principal_id}`` -> ``{lookup_id: {...TokenRecord fields...}}``,
  one entry per principal, written with CAS. Gives O(1) list-by-principal
  (the common case: every route is scoped to the caller's own principal).
  Partitioned by *principal_id* (the Keycloak `sub` claim, stable across
  group/uid changes) rather than POSIX uid -- a PAT record must not need any
  authorization-adjacent lookup just to know where it lives.
* ``lookup-owner/{lookup_id}`` -> ``{"principal_id": <id>}``, one entry per
  lookup_id, written once at mint time. Gives O(1) ownership lookup so the
  API layer can distinguish "unknown lookup_id" (404) from "lookup_id exists
  but belongs to someone else" (403) without a Vault LIST across every
  principal, and is what ``get_by_lookup_id()`` uses to answer validation's
  "who is this token?" question with a single indexed hop.
``revoke()`` is a single CAS write that sets ``revoked_at`` on the
principal's by-principal entry. That field IS the enforcement for a PAT:
``pat_auth.resolve_pat_principal`` reads the record from Vault on every
request (``get_by_lookup_id()``) and rejects one whose ``revoked_at`` is
set, so a revocation takes effect on the next request, on every replica.
The same field is what the portal's token list shows, and the record stays
(as a tombstone) until ``sweep_expired()`` removes it once expired, or
``delete_inactive()`` removes it at its owner's request.

Expiry is nullable: ``expires_at: float | None``, where ``None`` means the
PAT never expires -- an explicit opt-in (see ``api/tokens.py``'s
``MintTokenRequest.never_expires``), not the default. A record with
``expires_at=None`` is never touched by ``sweep_expired()`` and is always
"live" for the name-uniqueness check in ``_collides()`` below (until
revoked) -- there being no natural expiry to fall back on is exactly why
requiring an explicit opt-in matters.

``name`` is a unique-per-principal identifier, not free text (issue #116):
two records for the same principal may not share a name, compared
case-insensitively. Only *live* records (``revoked_at`` unset and not yet
past ``expires_at``, or never-expiring) count as a collision -- a name freed
up by revocation or natural expiry can be reused without confusion, since the
dead record cannot be mistaken for the new one. ``add()`` enforces
this itself (see ``_check_name_available`` and each backend's ``add()``)
rather than leaving it to a caller-side check-then-write, because a
caller-side check racing two concurrent mints (e.g. two broker replicas)
could let both pass the check before either writes. Both backends' single
per-principal record is small enough that a full scan of it at mint time is
fine -- no separate name index. For ``VaultTokenRegistryBackend``
specifically, the uniqueness check re-runs on every iteration of ``add()``'s
existing read-modify-write CAS retry loop (the same one that already
protects the by-principal write from lost updates), so a loser that retries
after a conflict re-checks against the winner's just-written data rather
than a stale read from before the race.

``last_used_at`` is updated via ``touch_last_used()``, called from the PAT
validation path (``pat_auth.py``) -- throttled there to at most once per
several minutes per lookup_id (see ``pat_auth.LastUsedTracker``), since a
write on every single ``/mcp`` request would hammer the KV store. This
module's ``touch_last_used()`` itself is unconditional; the throttling is the
caller's responsibility, exactly like the mint-rate-limiter in
``api/tokens.py`` is a caller-side, in-process-only concern layered on top of
this durable store.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, assert_never

import structlog

from af_mcp_broker.config import InMemoryBackendConfig, VaultBackendConfig
from af_mcp_broker.constants import MAX_CAS_RETRIES
from af_mcp_broker.errors import BrokerError
from af_mcp_broker.shared_state import FallbackSharedState, InMemorySharedState
from af_mcp_broker.vault_kv import (
    CasConflictError,
    VaultConnections,
    VaultError,
    VaultKV,
    kv_path_segment,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from af_mcp_broker.config import Settings
    from af_mcp_broker.shared_state import SharedState

log = structlog.get_logger(__name__)


class DuplicateNameError(BrokerError):
    """Raised by add() when a record's ``name`` collides, case-insensitively, with an existing live (non-revoked, unexpired or never-expiring) record for the same principal -- see this module's docstring for the uniqueness rule."""

    def __init__(self, principal_id: str, name: str) -> None:
        self.principal_id = principal_id
        self.name = name
        super().__init__(f"Token name {name!r} is already in use.")


@dataclass(frozen=True)
class TokenRecord:
    """Metadata for one broker-issued identity PAT.

    Deliberately does NOT carry the PAT's plaintext secret, nor anything it
    could be reconstructed from -- only ``secret_hash`` (see ``pat.py``). The
    plaintext is returned to the caller exactly once, in the mint response;
    this record exists solely so the broker can validate a presented PAT and
    the portal can list/revoke what a principal has minted.

    Carries no groups and no authorization data of any kind -- see this
    module's docstring on the PAT-store/principal-cache split. ``principal_id``
    is the Keycloak ``sub`` claim; POSIX uid/gid/groups are resolved fresh at
    validation time from ``principal_cache.py``, never read off this record.

    ``permission_grant`` is the one deliberate exception (issue #144 step 4):
    ``None`` for an identity PAT (the default, and every PAT minted
    before this field existed), or an explicit, immutable set of permission
    names for a **permission PAT**. It is a RESTRICTION on top of the
    principal's current permissions, never a substitute for them --
    ``pat_auth._resolve_authority`` copies it onto the resulting
    ``Principal`` unchanged, and ``authorization.get_principal_permissions``
    intersects it with whatever the principal's *current* groups grant. A
    record whose ``permission_grant`` happens to name a permission the
    principal doesn't currently hold (e.g. because they lost a group after
    this PAT was minted, or -- for a test -- because the record was
    constructed directly) is not a data-integrity problem: the intersection
    at request time simply never grants it, regardless of how it got here.
    """

    lookup_id: str
    principal_id: str
    secret_hash: str
    name: str
    created_at: float
    expires_at: float | None
    revoked_at: float | None
    last_used_at: float | None
    # Free-text, user-supplied, purely self-descriptive -- never consumed by
    # the broker itself (issue #116). None when the caller didn't supply one.
    note: str | None = None
    # See this dataclass's docstring. None (the default) for every identity
    # PAT; a permission PAT's grant otherwise -- see also Principal
    # .permission_grant and get_principal_permissions.
    permission_grant: frozenset[str] | None = None
    # The CIMD client_id of the MCP client the OAuth bootstrap minted this
    # PAT for. None for a PAT minted on the portal, and for a bootstrap PAT
    # stored before records carried the field.
    client_id: str | None = None

    def is_active(self, now: float) -> bool:
        """Return True if this record is neither revoked nor past its ``expires_at`` as of *now*. A never-expiring, unrevoked record is always active."""
        return self.revoked_at is None and (
            self.expires_at is None or self.expires_at > now
        )

    def holds_name(self, name: str, now: float) -> bool:
        """Return True if this record is active as of *now* and its name equals *name*, ignoring case: such a record blocks another PAT of its principal from taking *name*."""
        return self.is_active(now) and self.name.casefold() == name.casefold()


def _collides(existing: TokenRecord, candidate: TokenRecord, now: float) -> bool:
    """Return True if *existing* is a live record that blocks *candidate*'s name."""
    return existing.lookup_id != candidate.lookup_id and existing.holds_name(
        candidate.name, now
    )


def default_token_name(lookup_id: str, created_at: float) -> str:
    """Server-generated name (``mcp-YYYYMMDD-<lookup_id prefix>``) used when the caller didn't supply one at mint time."""
    date_str = datetime.fromtimestamp(created_at, tz=UTC).strftime("%Y%m%d")
    return f"mcp-{date_str}-{lookup_id[:8]}"


@dataclass(frozen=True)
class SweepStats:
    """Counts returned by ``TokenRegistryBackend.sweep_expired()`` -- what a single sweep pass actually did, for the CLI's structlog line and (for ``VaultTokenRegistryBackend``) test assertions on Vault-only bookkeeping.

    ``owners_removed`` is always 0 for ``InMemoryTokenRegistryBackend``: it
    has no separate lookup-owner index (``owner_principal_id()`` scans the
    by-principal dicts directly), so there's nothing extra to delete beyond
    the record itself.
    """

    records_removed: int
    owners_removed: int
    principals_emptied: int


class TokenRegistryBackend(ABC):
    """Durable per-principal storage for broker-issued identity PAT metadata."""

    @abstractmethod
    async def add(self, record: TokenRecord) -> None:
        """Persist a newly minted record.

        Raises DuplicateNameError if *record*'s name collides, case-
        insensitively, with an existing live record for the same principal --
        see this module's docstring for the uniqueness rule.
        """

    @abstractmethod
    async def list_for_principal(self, principal_id: str) -> list[TokenRecord]:
        """Return every record owned by *principal_id*, newest ``created_at`` first."""

    @abstractmethod
    async def get(self, principal_id: str, lookup_id: str) -> TokenRecord | None:
        """Return the record for (*principal_id*, *lookup_id*), or None if absent."""

    @abstractmethod
    async def owner_principal_id(self, lookup_id: str) -> str | None:
        """Return the principal_id that owns *lookup_id*, or None if *lookup_id* is unknown.

        Lets the API layer distinguish "unknown token" (404) from "token
        exists but you don't own it" (403) without needing a principal-scoped
        lookup first.
        """

    @abstractmethod
    async def revoke(
        self, principal_id: str, lookup_id: str, revoked_at: float
    ) -> TokenRecord | None:
        """Mark (*principal_id*, *lookup_id*) revoked; returns the updated record, or None if *lookup_id* is unknown or not owned by *principal_id*."""

    @abstractmethod
    async def revoke_all(
        self, principal_id: str, revoked_at: float
    ) -> list[TokenRecord]:
        """Mark every record of *principal_id* that is still active as of *revoked_at* revoked, in one write; return the records this call revoked.

        A record that is already revoked keeps its original ``revoked_at``,
        and an expired one is left alone (it can no longer authenticate).
        Returns an empty list when *principal_id* has nothing to revoke.
        """

    async def get_by_lookup_id(self, lookup_id: str) -> TokenRecord | None:
        """Return the record for *lookup_id* regardless of owner, or None if unknown.

        A concrete (non-abstract) convenience built from ``owner_principal_id()``
        + ``get()`` -- the primary operation PAT validation needs (``pat_auth.
        resolve_pat_principal``): validation only ever has the token's own
        ``lookup_id``, not the owning principal_id, so this collapses what
        would otherwise be two round trips at every call site into one.
        Implemented once here rather than duplicated in both backends.
        """
        principal_id = await self.owner_principal_id(lookup_id)
        if principal_id is None:
            return None
        return await self.get(principal_id, lookup_id)

    @abstractmethod
    async def touch_last_used(
        self, principal_id: str, lookup_id: str, at: float
    ) -> None:
        """Best-effort update of a record's ``last_used_at``. A no-op if *lookup_id* is unknown or not owned by *principal_id* -- validation has already succeeded by the time this is called, so there is nothing more useful to do with a lost race against a concurrent revoke than silently skip the write."""

    @abstractmethod
    async def delete_inactive(
        self,
        principal_id: str,
        *,
        now: float,
        lookup_ids: frozenset[str] | None = None,
    ) -> list[str]:
        """Hard-delete *principal_id*'s records that are revoked or expired as of *now*; return the deleted lookup_ids.

        Restricted to *lookup_ids* when given (a requested id that is still
        active, or not owned by *principal_id*, is silently skipped).
        Active records are never deleted. A record only ever moves from
        active to inactive, never back, so a caller may check a record's
        state first and rely on it still holding here.
        """

    @abstractmethod
    async def sweep_expired(self, *, grace_seconds: int) -> SweepStats:
        """Remove every record whose ``expires_at`` is set and more than *grace_seconds* in the past, across all principals.

        Never-expiring records (``expires_at is None``) are never touched by
        this method -- there is no natural expiry to sweep against; they are
        only ever removed by an explicit revoke followed by... nothing, they
        simply stay listed as revoked forever (same as any revoked record
        within its own grace window).

        The grace window is deliberate, not an implementation accident: a
        token that just expired is still meaningful to show the caller as
        "expired" on the portal's token list for a while, rather than
        vanishing the instant its own ``expires_at`` passes. Live records
        (``expires_at`` still in the future, or never-expiring) and records
        expired less than *grace_seconds* ago are both left untouched.
        """


# ---------------------------------------------------------------------------
# In-memory backend -- local-dev fallback.
# ---------------------------------------------------------------------------


class InMemoryTokenRegistryBackend(TokenRegistryBackend):
    """Process-local, single-replica ``TokenRegistryBackend``.

    Lost on restart -- fine for local dev, not for a multi-replica
    deployment (see this module's docstring). Self-sweeps expired records on
    every mutating call so a long-running dev broker doesn't accumulate
    unbounded state.
    """

    def __init__(self) -> None:
        self._by_principal: dict[str, dict[str, TokenRecord]] = {}
        self._lock = asyncio.Lock()

    def _sweep_expired_locked(self, *, grace_seconds: float = 0.0) -> SweepStats:
        """Remove records expired more than *grace_seconds* in the past.

        Called with the default ``grace_seconds=0.0`` from ``add()`` --
        the existing self-sweep, unchanged -- and with a caller-supplied
        grace from the public ``sweep_expired()`` below (see that method's
        docstring for why a grace window exists at all).
        """
        now = time.time()
        cutoff = now - grace_seconds
        records_removed = 0
        principals_emptied = 0
        for principal_id, lookup_ids in list(self._by_principal.items()):
            expired = [
                lookup_id
                for lookup_id, r in lookup_ids.items()
                if r.expires_at is not None and r.expires_at <= cutoff
            ]
            for lookup_id in expired:
                del lookup_ids[lookup_id]
            records_removed += len(expired)
            if not lookup_ids:
                del self._by_principal[principal_id]
                principals_emptied += 1
        return SweepStats(
            records_removed=records_removed,
            owners_removed=0,
            principals_emptied=principals_emptied,
        )

    async def sweep_expired(self, *, grace_seconds: int) -> SweepStats:
        async with self._lock:
            return self._sweep_expired_locked(grace_seconds=grace_seconds)

    async def delete_inactive(
        self,
        principal_id: str,
        *,
        now: float,
        lookup_ids: frozenset[str] | None = None,
    ) -> list[str]:
        async with self._lock:
            principal_map = self._by_principal.get(principal_id, {})
            removed = [
                lookup_id
                for lookup_id, r in principal_map.items()
                if (lookup_ids is None or lookup_id in lookup_ids)
                and not r.is_active(now)
            ]
            for lookup_id in removed:
                del principal_map[lookup_id]
            if principal_id in self._by_principal and not principal_map:
                del self._by_principal[principal_id]
            return removed

    async def add(self, record: TokenRecord) -> None:
        async with self._lock:
            self._sweep_expired_locked()
            now = time.time()
            for existing in self._by_principal.get(record.principal_id, {}).values():
                if _collides(existing, record, now):
                    raise DuplicateNameError(record.principal_id, record.name)
            self._by_principal.setdefault(record.principal_id, {})[record.lookup_id] = (
                record
            )

    async def list_for_principal(self, principal_id: str) -> list[TokenRecord]:
        rows = list(self._by_principal.get(principal_id, {}).values())
        rows.sort(key=lambda r: r.created_at, reverse=True)
        return rows

    async def get(self, principal_id: str, lookup_id: str) -> TokenRecord | None:
        return self._by_principal.get(principal_id, {}).get(lookup_id)

    async def owner_principal_id(self, lookup_id: str) -> str | None:
        for principal_id, lookup_ids in self._by_principal.items():
            if lookup_id in lookup_ids:
                return principal_id
        return None

    async def revoke(
        self, principal_id: str, lookup_id: str, revoked_at: float
    ) -> TokenRecord | None:
        async with self._lock:
            principal_map = self._by_principal.get(principal_id)
            if principal_map is None or lookup_id not in principal_map:
                return None
            updated = replace(principal_map[lookup_id], revoked_at=revoked_at)
            principal_map[lookup_id] = updated
            return updated

    async def revoke_all(
        self, principal_id: str, revoked_at: float
    ) -> list[TokenRecord]:
        async with self._lock:
            principal_map = self._by_principal.get(principal_id, {})
            revoked = [
                replace(r, revoked_at=revoked_at)
                for r in principal_map.values()
                if r.is_active(revoked_at)
            ]
            for record in revoked:
                principal_map[record.lookup_id] = record
            return revoked

    async def touch_last_used(
        self, principal_id: str, lookup_id: str, at: float
    ) -> None:
        async with self._lock:
            principal_map = self._by_principal.get(principal_id)
            if principal_map is None or lookup_id not in principal_map:
                return
            principal_map[lookup_id] = replace(
                principal_map[lookup_id], last_used_at=at
            )


# ---------------------------------------------------------------------------
# Vault/OpenBao backend.
# ---------------------------------------------------------------------------


def _record_to_fields(record: TokenRecord) -> dict[str, Any]:
    return {
        "lookup_id": record.lookup_id,
        "principal_id": record.principal_id,
        "secret_hash": record.secret_hash,
        "name": record.name,
        "created_at": record.created_at,
        "expires_at": record.expires_at,
        "revoked_at": record.revoked_at,
        "last_used_at": record.last_used_at,
        "note": record.note,
        # Sorted for a stable on-disk representation (set/frozenset iteration
        # order is not guaranteed) -- None (identity PAT) stored as None, not
        # an empty list, so _record_from_fields can distinguish "no grant at
        # all" from "a grant of zero permissions" (the latter never arises
        # from mint_token today, but the round trip should still be exact).
        "permission_grant": (
            sorted(record.permission_grant)
            if record.permission_grant is not None
            else None
        ),
        "client_id": record.client_id,
    }


def _decode_permission_grant(fields: dict[str, Any]) -> frozenset[str] | None:
    """Decode ``permission_grant`` from raw KV *fields*, failing CLOSED on unmigrated records.

    A record in the capability-era on-disk format keys its grant
    ``capability_grant`` rather than ``permission_grant``. If that key holds a non-null grant and
    no ``permission_grant`` is present, the record is an unmigrated *scoped*
    PAT: decoding it as None would silently widen the restriction to
    "unrestricted", so it decodes as frozenset() (deny-all) until the
    one-time migration (scripts/migrate-pat-capability-grant.py) rewrites
    the key. A legacy ``capability_grant: null`` (an unscoped identity PAT)
    decodes as None, same as an unscoped ``permission_grant`` -- nothing to widen.
    """
    if fields.get("permission_grant") is not None:
        return frozenset(fields["permission_grant"])
    if fields.get("capability_grant") is not None:
        log.warning(
            "token_registry.unmigrated_grant_denied",
            lookup_id=fields.get("lookup_id"),
        )
        return frozenset()
    return None


def _record_from_fields(fields: dict[str, Any]) -> TokenRecord:
    return TokenRecord(
        lookup_id=fields["lookup_id"],
        principal_id=fields["principal_id"],
        secret_hash=fields["secret_hash"],
        name=fields["name"],
        created_at=float(fields["created_at"]),
        expires_at=(
            float(fields["expires_at"])
            if fields.get("expires_at") is not None
            else None
        ),
        revoked_at=(
            float(fields["revoked_at"])
            if fields.get("revoked_at") is not None
            else None
        ),
        last_used_at=(
            float(fields["last_used_at"])
            if fields.get("last_used_at") is not None
            else None
        ),
        note=fields.get("note"),
        permission_grant=_decode_permission_grant(fields),
        client_id=fields.get("client_id"),
    )


def _expired_past_cutoff(fields: dict[str, Any], cutoff: float) -> bool:
    """Return True if the raw KV *fields* decode to a record whose ``expires_at`` is set and at or before *cutoff*. Never-expiring records (``expires_at`` absent/None) are never "expired"."""
    expires_at = _record_from_fields(fields).expires_at
    return expires_at is not None and expires_at <= cutoff


def _is_inactive(fields: dict[str, Any], now: float) -> bool:
    """Return True if the raw KV *fields* decode to a record that is revoked, or whose ``expires_at`` is set and at or before *now*. Never-expiring, unrevoked records are always active."""
    return not _record_from_fields(fields).is_active(now)


class VaultTokenRegistryBackend(TokenRegistryBackend):
    """``TokenRegistryBackend`` backed by Vault/OpenBao KV-v2 via a shared ``VaultKV`` transport client.

    See this module's docstring for the KV layout and the write-ordering
    rationale in ``revoke()``. Not thread-safe across processes beyond
    Vault's own CAS guarantees -- concurrent writers for the same principal
    retry on a version conflict (bounded by ``MAX_CAS_RETRIES``), exactly
    like ``credentials/oauth21.py``'s ``OAuth21Provider`` handles refresh
    races.
    """

    def __init__(self, *, vault_kv: VaultKV, kv_path_prefix: str) -> None:
        self._vault_kv = vault_kv
        self._kv_path_prefix = kv_path_prefix.strip("/")

    def _by_principal_prefix(self) -> str:
        return f"{self._kv_path_prefix}/by-principal"

    def _principal_path(self, principal_id: str) -> str:
        return f"{self._kv_path_prefix}/by-principal/{kv_path_segment(principal_id)}"

    def _owner_path(self, lookup_id: str) -> str:
        return f"{self._kv_path_prefix}/lookup-owner/{kv_path_segment(lookup_id)}"

    async def add(self, record: TokenRecord) -> None:
        path = self._principal_path(record.principal_id)
        now = time.time()
        for _attempt in range(MAX_CAS_RETRIES):
            current = await self._vault_kv.get(path)
            data, version = current if current is not None else ({}, None)
            # Re-checked on every retry against the just-re-read data, not
            # just once up front -- see this module's docstring for why that
            # matters: a loser retrying after a CAS conflict must re-evaluate
            # uniqueness against whatever the winner just wrote, not a stale
            # read from before the race.
            for fields in data.values():
                existing = _record_from_fields(fields)
                if _collides(existing, record, now):
                    raise DuplicateNameError(record.principal_id, record.name)
            data = dict(data)
            data[record.lookup_id] = _record_to_fields(record)
            try:
                await self._vault_kv.write_cas(path, data, version)
                break
            except CasConflictError:
                continue
        else:
            raise VaultError(
                f"add(): exceeded retry budget for principal_id={record.principal_id!r}"
            )

        # Ownership index: written once at mint time, never mutated again --
        # a plain create (expected_version=None) is correct even under a
        # (vanishingly unlikely) lookup_id collision, since the same
        # lookup_id can only ever belong to the principal that first minted
        # it. A CasConflictError here just means a previous attempt of this same
        # add() already recorded it -- nothing to do.
        with contextlib.suppress(CasConflictError):
            await self._vault_kv.write_cas(
                self._owner_path(record.lookup_id),
                {"principal_id": record.principal_id},
                None,
            )

    async def list_for_principal(self, principal_id: str) -> list[TokenRecord]:
        current = await self._vault_kv.get(self._principal_path(principal_id))
        if current is None:
            return []
        data, _version = current
        rows = [_record_from_fields(fields) for fields in data.values()]
        rows.sort(key=lambda r: r.created_at, reverse=True)
        return rows

    async def get(self, principal_id: str, lookup_id: str) -> TokenRecord | None:
        current = await self._vault_kv.get(self._principal_path(principal_id))
        if current is None:
            return None
        data, _version = current
        fields = data.get(lookup_id)
        return _record_from_fields(fields) if fields is not None else None

    async def owner_principal_id(self, lookup_id: str) -> str | None:
        current = await self._vault_kv.get(self._owner_path(lookup_id))
        if current is None:
            return None
        data, _version = current
        return str(data["principal_id"])

    async def revoke(
        self, principal_id: str, lookup_id: str, revoked_at: float
    ) -> TokenRecord | None:
        existing = await self.get(principal_id, lookup_id)
        if existing is None:
            return None

        path = self._principal_path(principal_id)
        for _attempt in range(MAX_CAS_RETRIES):
            current = await self._vault_kv.get(path)
            if current is None:
                return None
            data, version = current
            fields = data.get(lookup_id)
            if fields is None:
                return None
            fields = dict(fields)
            fields["revoked_at"] = revoked_at
            new_data = dict(data)
            new_data[lookup_id] = fields
            try:
                await self._vault_kv.write_cas(path, new_data, version)
                return _record_from_fields(fields)
            except CasConflictError:
                continue
        raise VaultError(
            "revoke(): exceeded retry budget updating "
            f"principal_id={principal_id!r} lookup_id={lookup_id!r}"
        )

    async def revoke_all(
        self, principal_id: str, revoked_at: float
    ) -> list[TokenRecord]:
        path = self._principal_path(principal_id)
        for _attempt in range(MAX_CAS_RETRIES):
            current = await self._vault_kv.get(path)
            if current is None:
                return []
            data, version = current
            # Recomputed on every retry against the just-re-read data, for
            # the same reason as add()'s CAS loop.
            new_data = dict(data)
            revoked: list[TokenRecord] = []
            for lookup_id, fields in data.items():
                if _record_from_fields(fields).is_active(revoked_at):
                    new_fields = dict(fields)
                    new_fields["revoked_at"] = revoked_at
                    new_data[lookup_id] = new_fields
                    revoked.append(_record_from_fields(new_fields))
            if not revoked:
                return []
            try:
                await self._vault_kv.write_cas(path, new_data, version)
            except CasConflictError:
                continue
            return revoked
        raise VaultError(
            f"revoke_all(): exceeded retry budget for principal_id={principal_id!r}"
        )

    async def touch_last_used(
        self, principal_id: str, lookup_id: str, at: float
    ) -> None:
        path = self._principal_path(principal_id)
        for _attempt in range(MAX_CAS_RETRIES):
            current = await self._vault_kv.get(path)
            if current is None:
                return
            data, version = current
            fields = data.get(lookup_id)
            if fields is None:
                return
            fields = dict(fields)
            fields["last_used_at"] = at
            new_data = dict(data)
            new_data[lookup_id] = fields
            try:
                await self._vault_kv.write_cas(path, new_data, version)
            except CasConflictError:
                continue
            else:
                return
        # Best-effort only (see the ABC docstring) -- log rather than raise,
        # since this is called from the hot validation path and must never
        # turn a successful auth into a 500.
        log.warning(
            "token_registry.touch_last_used_retry_budget_exceeded",
            subject=principal_id,
            lookup_id=lookup_id,
        )

    async def _remove_records(
        self, path: str, should_remove: Callable[[str, dict[str, Any]], bool]
    ) -> tuple[list[str], bool]:
        """Remove the records of the by-principal entry at *path* for which ``should_remove(lookup_id, fields)`` holds, plus their lookup-owner entries.

        Returns the removed lookup_ids and whether the principal's entry was
        left empty. An emptied entry is kept, never deleted: KV-v2's metadata
        delete has no check-and-set, so deleting would drop a record a
        concurrent ``add()`` wrote after this read. The empty entry costs
        nothing -- reads see no records, and ``add()`` writes it with CAS on
        the version it read. Shared by ``sweep_expired()`` and
        ``delete_inactive()``, so the CAS loop and the owner-index cleanup
        live in one place.
        """
        removed: list[str] = []
        emptied = False
        for _attempt in range(MAX_CAS_RETRIES):
            current = await self._vault_kv.get(path)
            if current is None:
                # Already gone -- a concurrent sweep/revoke/expiry race.
                break
            data, version = current
            # Recomputed on every retry against the just-re-read data, same
            # reasoning as add()'s CAS loop: a conflict means something else
            # wrote this principal's entry in between, so the set of records
            # to remove must be re-evaluated against that write, not replayed
            # from a stale read.
            to_remove = [
                lookup_id
                for lookup_id, fields in data.items()
                if should_remove(lookup_id, fields)
            ]
            if not to_remove:
                break
            remaining = {
                lookup_id: fields
                for lookup_id, fields in data.items()
                if lookup_id not in to_remove
            }
            try:
                await self._vault_kv.write_cas(path, remaining, version)
            except CasConflictError:
                continue
            emptied = not remaining
            removed = to_remove
            break
        else:
            raise VaultError(f"exceeded retry budget removing records at path={path!r}")

        for lookup_id in removed:
            await self._vault_kv.delete_metadata(self._owner_path(lookup_id))
        return removed, emptied

    async def delete_inactive(
        self,
        principal_id: str,
        *,
        now: float,
        lookup_ids: frozenset[str] | None = None,
    ) -> list[str]:
        removed, _emptied = await self._remove_records(
            self._principal_path(principal_id),
            lambda lookup_id, fields: (
                (lookup_ids is None or lookup_id in lookup_ids)
                and _is_inactive(fields, now)
            ),
        )
        return removed

    async def sweep_expired(self, *, grace_seconds: int) -> SweepStats:
        now = time.time()
        cutoff = now - grace_seconds

        records_removed = 0
        owners_removed = 0
        principals_emptied = 0

        prefix = self._by_principal_prefix()
        for principal_key in await self._vault_kv.list(prefix):
            removed_this_principal, emptied = await self._remove_records(
                f"{prefix}/{principal_key}",
                lambda _lookup_id, fields: _expired_past_cutoff(fields, cutoff),
            )
            principals_emptied += int(emptied)
            owners_removed += len(removed_this_principal)
            records_removed += len(removed_this_principal)

        return SweepStats(
            records_removed=records_removed,
            owners_removed=owners_removed,
            principals_emptied=principals_emptied,
        )


def build_token_registry_backend(
    settings: Settings, vaults: VaultConnections
) -> TokenRegistryBackend:
    """Build the backend selected by ``settings.token_registry_backend``.

    *vaults* hands out the process-wide Vault transport for the
    ``VaultConfig`` the selected backend carries. The ``match`` is exhaustive
    over the config union: ``assert_never`` makes
    mypy fail when a backend name is added without a branch here.
    """
    backend = settings.token_registry
    match backend:
        case InMemoryBackendConfig():
            return InMemoryTokenRegistryBackend()
        case VaultBackendConfig(vault=vault):
            return VaultTokenRegistryBackend(
                vault_kv=vaults.connect(vault),
                kv_path_prefix=settings.vault_kv_paths.token_registry,
            )
        case _:
            assert_never(backend)


# Rate limit is per-uid and intentionally separate from
# CredentialCache's failed-unlock limiter (credentials/cache.py) — that one
# guards against passphrase brute-forcing; this one guards against unbounded
# token issuance, a different threat with a different sane threshold.
#
# The counter lives in the broker's SharedState (shared_state.py), so the cap
# holds across replicas instead of multiplying by the replica count. It is
# still a soft anti-abuse counter, not a security boundary, so an outage of
# the shared store degrades to a per-replica count (FallbackSharedState)
# rather than refusing mints. It stays out of the Vault KV record the
# TokenRegistryBackend uses: that would add a durable write on every mint
# attempt purely to guard a convenience threshold (the per-replica limit issue #115 describes).
_MAX_MINTS_PER_HOUR = 10
_MINT_RATE_WINDOW_SECONDS = 60 * 60

# ---------------------------------------------------------------------------
# Registry orchestration -- rate limiting + the durable TokenRegistryBackend.
# ---------------------------------------------------------------------------


class PatMintRateLimitError(BrokerError):
    """Raised when a principal exceeds the mint-rate limit.

    *retry_after_seconds* is how long until the current mint window closes.
    """

    def __init__(self, message: str, *, retry_after_seconds: int) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


def pat_mint_key(subject: str) -> str:
    """Shared-state key of *subject*'s PAT mint counter."""
    return f"pat-mint:{subject}"


class TokenRegistry:
    """Process-facing API for the manual bearer-token bootstrap routes.

    Delegates durable metadata storage to a ``TokenRegistryBackend`` (in-
    memory or Vault/OpenBao -- see token_registry.py, chosen by
    ``settings.token_registry_backend``); keeps the per-principal mint-rate-
    limit window in the injected ``SharedState`` (see the constant above), so
    the cap is shared by every replica when a store is configured. If the
    store is unreachable the window degrades to a per-replica count and logs
    ``token_registry.shared_state_unavailable``.

    Keyed by ``principal.subject``, not ``principal.uid`` -- issue #148 made
    POSIX identity optional, and this endpoint only requires a Keycloak JWT
    (see this module's docstring), so its callers commonly have no uid at
    all. Keying this limiter by uid would mean every such principal shares
    one rate-limit bucket, letting one heavy minter lock out every other
    POSIX-less caller; subject is always present and unique per principal.
    """

    def __init__(
        self,
        backend: TokenRegistryBackend,
        shared_state: SharedState | None = None,
    ) -> None:
        self._backend = backend
        self._shared_state = FallbackSharedState(
            shared_state or InMemorySharedState(),
            component="token_registry",
            effect="PAT mint cap is per-replica until the store recovers",
        )
        self._log = structlog.get_logger(__name__).bind(component="TokenRegistry")

    async def check_mint_rate_limit(self, subject: str) -> None:
        """Raise PatMintRateLimitError if *subject* has hit the per-hour mint cap."""
        window = await self._shared_state.get_window(pat_mint_key(subject))
        if window is not None and window.count >= _MAX_MINTS_PER_HOUR:
            retry_after_seconds = math.ceil(window.ttl_seconds)
            raise PatMintRateLimitError(
                f"Too many tokens minted for subject={subject!r}. "
                f"Try again in {retry_after_seconds}s.",
                retry_after_seconds=retry_after_seconds,
            )

    async def record_mint(self, subject: str) -> None:
        await self._shared_state.incr_window(
            pat_mint_key(subject), _MINT_RATE_WINDOW_SECONDS
        )

    async def put(self, record: TokenRecord) -> None:
        await self._backend.add(record)
        self._log.info(
            "token_registry.minted",
            lookup_id=record.lookup_id,
            subject=record.principal_id,
            expires_at=record.expires_at,
        )

    async def list_for_principal(self, principal_id: str) -> list[TokenRecord]:
        return await self._backend.list_for_principal(principal_id)

    async def owner_principal_id(self, lookup_id: str) -> str | None:
        return await self._backend.owner_principal_id(lookup_id)

    async def get(self, principal_id: str, lookup_id: str) -> TokenRecord | None:
        return await self._backend.get(principal_id, lookup_id)

    async def revoke_all(self, principal_id: str) -> list[TokenRecord]:
        """Revoke every active token *principal_id* owns in one write; return the revoked records."""
        records = await self._backend.revoke_all(principal_id, revoked_at=time.time())
        for record in records:
            self._log.info(
                "token_registry.revoked",
                lookup_id=record.lookup_id,
                subject=principal_id,
            )
        return records

    async def delete_inactive(
        self, principal_id: str, lookup_ids: frozenset[str] | None = None
    ) -> list[str]:
        """Delete *principal_id*'s revoked or expired records (only *lookup_ids*, when given); return the deleted lookup_ids."""
        deleted = await self._backend.delete_inactive(
            principal_id, now=time.time(), lookup_ids=lookup_ids
        )
        for lookup_id in deleted:
            self._log.info(
                "token_registry.deleted", lookup_id=lookup_id, subject=principal_id
            )
        return deleted

    async def revoke(self, principal_id: str, lookup_id: str) -> TokenRecord | None:
        record = await self._backend.revoke(
            principal_id, lookup_id, revoked_at=time.time()
        )
        if record is not None:
            self._log.info(
                "token_registry.revoked", lookup_id=lookup_id, subject=principal_id
            )
        return record
