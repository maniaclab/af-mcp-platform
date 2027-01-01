"""One offboarding sweep pass: find who holds something, ask the directory about each, and remove what the departed hold.

Candidates are the subjects with a record in any Vault-backed per-user store
the sweep can enumerate with a KV LIST: the OAuth 2.1 token store
(``tokens``), the x509, krb5 and ServiceX link stores, the token registry
(``token-registry``, PATs) and the MCP client approvals
(``client-authorizations``). A subject whose registry entry holds only
revoked or expired PATs, or whose approval entry is empty, holds nothing
there.

Removal does what the subject's own unlink does, through the same calls:
``OAuth21Provider.revoke`` for each linked oauth21-direct alias (RFC 7009
revocation where the entry has a ``revocation_endpoint``, then the delete),
and the store ``delete`` that ``KrbTokenProvider.unlink``,
``ServiceXProvider.unlink`` and x509's self-unlink call. A stored token whose
alias is no longer configured has no revocation endpoint to call and is only
deleted. PATs are revoked with ``TokenRegistry.revoke_all`` and approvals
deleted, as an admin's revocation does. Last, the subject's persisted
principal-cache record (``principal-cache``: email, display name, groups and
POSIX identity) is deleted: personal data with no use once the user has gone.

A principal-cache record alone does not make a subject a candidate: every
user the broker has resolved has one, so enumerating them would ask the
directory about everyone, every run. Such a record is removed only together
with something the subject held.

Unlink also drops the replica's in-process credential cache entries. The
sweep runs in its own pod, which caches nothing; the broker replicas' cached
entries for a departed subject are unreachable, because every request
(JWT, PAT, broker-token redeem) re-checks that the subject is enabled and a
member, and they expire on their own.

The time each subject was first seen gone lives in one Vault record,
``<kvRoot>/offboarding/gone-since``, written with check-and-set at the end of
the run. Only the CronJob writes it, and the CronJob never runs two passes at
once (``concurrencyPolicy: Forbid``), so the sweep takes no lease: a second
writer racing it anyway loses the check-and-set and fails its run.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx2
import structlog
from pydantic import SecretStr

from af_mcp_broker.audit import AuditRecord, write_audit
from af_mcp_broker.errors import BrokerError, require
from af_mcp_broker.logging import current_request_id
from af_mcp_broker.offboarding.decision import decide, observe
from af_mcp_broker.principal import Principal
from af_mcp_broker.vault_kv import CasConflictError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from af_mcp_broker.client_authorizations import ClientAuthorizationBackend
    from af_mcp_broker.config import Settings, VaultKvPaths
    from af_mcp_broker.credentials.krb5_vault import Krb5VaultStore
    from af_mcp_broker.credentials.oauth21 import OAuth21Provider
    from af_mcp_broker.credentials.servicex_vault import VaultServiceXStore
    from af_mcp_broker.credentials.vault import VaultTokenStore
    from af_mcp_broker.credentials.x509_vault import VaultX509Store
    from af_mcp_broker.offboarding.decision import Observation
    from af_mcp_broker.principal_cache import VaultPrincipalCacheBackend
    from af_mcp_broker.principal_directory import PrincipalDirectory
    from af_mcp_broker.token_registry import TokenRegistry
    from af_mcp_broker.vault_kv import VaultKV

logger = structlog.get_logger(__name__)

# The store names a subject's holdings are reported under, as the deployment
# runbook names the Vault stores; a linked oauth21-direct account is
# "tokens/<alias>".
TOKEN_REGISTRY = "token-registry"  # noqa: S105 -- a store name, not a secret
CLIENT_AUTHORIZATIONS = "client-authorizations"
X509 = "x509"
KRB5 = "krb5"
SERVICEX = "servicex"
PRINCIPAL_CACHE = "principal-cache"
_TOKENS = "tokens/"

_MISSING_STORE = "a subject holds a record in a store the sweep did not enumerate"


def _folders(keys: list[str]) -> list[str]:
    """Return the folder children of a KV LIST answer: Vault marks them with a trailing "/"."""
    return [key.rstrip("/") for key in keys if key.endswith("/")]


def _leaves(keys: list[str]) -> list[str]:
    """Return the leaf records of a KV LIST answer."""
    return [key for key in keys if not key.endswith("/")]


def _principal(subject: str) -> Principal:
    """Return a principal carrying only *subject*: what the unlink calls read of it."""
    return Principal(
        subject=subject,
        email="",
        uid=None,
        gid=None,
        unixname=None,
        groups=[],
        raw_token=SecretStr(""),
    )


@dataclass(frozen=True)
class OffboardingStores:
    """The per-user stores the sweep enumerates and clears; a store is None when this deployment keeps none of it in Vault.

    *oauth21* is the configured oauth21-direct providers by alias, all built
    on *token_store*. *x509* is the x509 entries' stores by alias, empty when
    no x509 entry is configured; each also removes the record stored without
    an alias, which no entry's path covers.
    """

    vault_kv: VaultKV
    kv_paths: VaultKvPaths
    oauth21: Mapping[str, OAuth21Provider]
    token_store: VaultTokenStore | None
    x509: Mapping[str, VaultX509Store]
    krb5: Krb5VaultStore | None
    servicex: VaultServiceXStore | None
    token_registry: TokenRegistry | None
    client_authorizations: ClientAuthorizationBackend | None
    principal_cache: VaultPrincipalCacheBackend | None

    async def inventory(self) -> dict[str, list[str]]:
        """Return every subject holding something, with the sorted names of the stores it holds it in."""
        held: dict[str, set[str]] = {}

        def _add(subject: str, store: str) -> None:
            held.setdefault(subject, set()).add(store)

        if self.token_store is not None:
            prefix = self.kv_paths.tokens
            for subject in _folders(await self.vault_kv.list(prefix)):
                for alias in _leaves(await self.vault_kv.list(f"{prefix}/{subject}")):
                    _add(subject, f"{_TOKENS}{alias}")
        for store, present, prefix in (
            # Each x509 record, the entries' and the one without an alias,
            # sits under the subject's folder.
            (X509, bool(self.x509), self.kv_paths.x509),
            (KRB5, self.krb5 is not None, self.kv_paths.krb5),
            (SERVICEX, self.servicex is not None, self.kv_paths.servicex),
        ):
            if present:
                for subject in _folders(await self.vault_kv.list(prefix)):
                    _add(subject, store)
        if self.token_registry is not None:
            now = time.time()
            prefix = f"{self.kv_paths.token_registry}/by-principal"
            for subject in _leaves(await self.vault_kv.list(prefix)):
                records = await self.token_registry.list_for_principal(subject)
                if any(record.is_active(now) for record in records):
                    _add(subject, TOKEN_REGISTRY)
        if self.client_authorizations is not None:
            prefix = f"{self.kv_paths.client_authorizations}/by-principal"
            for subject in _leaves(await self.vault_kv.list(prefix)):
                if await self.client_authorizations.list_for_subject(subject):
                    _add(subject, CLIENT_AUTHORIZATIONS)
        if self.principal_cache is not None:
            # Only for subjects already holding something: see the module docstring.
            for subject in _leaves(
                await self.vault_kv.list(self.kv_paths.principal_cache)
            ):
                if subject in held:
                    _add(subject, PRINCIPAL_CACHE)
        return {subject: sorted(stores) for subject, stores in held.items()}

    async def remove(self, subject: str, stores: list[str]) -> None:
        """Remove what *subject* holds in *stores*: PATs and approvals first, so access ends before the credentials go."""
        if TOKEN_REGISTRY in stores:
            await require(self.token_registry, _MISSING_STORE).revoke_all(subject)
        if CLIENT_AUTHORIZATIONS in stores:
            approvals = require(self.client_authorizations, _MISSING_STORE)
            for authorization in await approvals.list_for_subject(subject):
                await approvals.delete(subject, authorization.client_id)
        for store in stores:
            if not store.startswith(_TOKENS):
                continue
            alias = store.removeprefix(_TOKENS)
            provider = self.oauth21.get(alias)
            if provider is not None:
                await provider.revoke(_principal(subject), alias)
            else:
                await require(self.token_store, _MISSING_STORE).delete(subject, alias)
        if X509 in stores:
            # Only a configured entry lists the x509 prefix, so the map is
            # not empty here.
            for x509 in self.x509.values():
                await x509.delete(subject)
        if KRB5 in stores:
            await require(self.krb5, _MISSING_STORE).delete(subject)
        if SERVICEX in stores:
            await require(self.servicex, _MISSING_STORE).delete(subject)
        if PRINCIPAL_CACHE in stores:
            await require(self.principal_cache, _MISSING_STORE).delete(subject)


class GoneSinceRecord:
    """The time each departed subject was first seen gone, as one KV-v2 record at ``{prefix}/gone-since``."""

    def __init__(self, vault_kv: VaultKV, *, kv_path_prefix: str) -> None:
        self._vault_kv = vault_kv
        self._path = f"{kv_path_prefix.strip('/')}/gone-since"

    async def read(self) -> tuple[dict[str, float], int | None]:
        """Return the record and its version, or an empty record and None before the first run."""
        current = await self._vault_kv.get(self._path)
        if current is None:
            return {}, None
        data, version = current
        return {subject: float(since) for subject, since in data.items()}, version

    async def write(self, gone_since: dict[str, float], version: int | None) -> None:
        """Replace the record read at *version*; raises ``CasConflictError`` when another writer got there first."""
        await self._vault_kv.write_cas(self._path, dict(gone_since), version)


@dataclass(frozen=True)
class SweepReport:
    """The counts of one run: subjects holding something, what the directory said of them, and what was removed."""

    dry_run: bool
    candidates: int
    present: int
    gone: int
    unknown: int
    due: int
    removed: int
    failed: int


class OffboardingSweep:
    """Runs one offboarding pass over *stores*, asking *directory* about each subject."""

    def __init__(
        self,
        *,
        stores: OffboardingStores,
        directory: PrincipalDirectory,
        record: GoneSinceRecord,
        settings: Settings,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._stores = stores
        self._directory = directory
        self._record = record
        self._settings = settings
        self._clock = clock

    async def run(self) -> SweepReport:
        """Run one pass; a run that cannot read the stores or write the record raises."""
        dry_run = self._settings.offboarding_dry_run
        now = self._clock()
        previous, version = await self._record.read()
        inventory = await self._stores.inventory()
        observations: dict[str, Observation] = {}
        for subject in sorted(inventory):
            observations[subject] = await observe(
                self._directory, subject, self._settings
            )
        decision = decide(
            previous,
            observations,
            now=now,
            grace_seconds=self._settings.offboarding_grace_days * 24 * 60 * 60,
        )

        gone_since = dict(decision.gone_since)
        removed = failed = 0
        for subject in decision.due:
            stores = inventory[subject]
            since = gone_since[subject]
            reason = observations[subject].reason
            if not dry_run:
                try:
                    await self._stores.remove(subject, stores)
                except (BrokerError, httpx2.HTTPError) as exc:
                    # Kept in the record, so the next run retries it.
                    logger.warning(
                        "offboarding.remove_failed",
                        subject=subject,
                        stores=stores,
                        error=str(exc),
                        exc_type=type(exc).__name__,
                    )
                    failed += 1
                    continue
                del gone_since[subject]
                removed += 1
            await self._audit(subject, stores, reason, since, dry_run=dry_run)

        try:
            await self._record.write(gone_since, version)
        except CasConflictError as exc:
            raise BrokerError(
                "the offboarding gone-since record changed during the run: "
                "another sweep ran at the same time"
            ) from exc

        report = SweepReport(
            dry_run=dry_run,
            candidates=len(observations),
            present=sum(o.presence == "present" for o in observations.values()),
            gone=sum(o.presence == "gone" for o in observations.values()),
            unknown=sum(o.presence == "unknown" for o in observations.values()),
            due=len(decision.due),
            removed=removed,
            failed=failed,
        )
        logger.info(
            "offboarding.completed",
            grace_days=self._settings.offboarding_grace_days,
            **asdict(report),
        )
        return report

    async def _audit(
        self,
        subject: str,
        stores: list[str],
        reason: str,
        since: float,
        *,
        dry_run: bool,
    ) -> None:
        """Log and audit one removed (or, in a dry run, would-be-removed) subject."""
        fields = {
            "subject": subject,
            "stores": stores,
            "reason": reason,
            "gone_since": since,
            "dry_run": dry_run,
        }
        if dry_run:
            action = "offboarding.removal_planned"
            logger.info("offboarding.removal_planned", **fields)
        else:
            action = "offboarding.removed"
            logger.info("offboarding.removed", **fields)
        await write_audit(
            AuditRecord(
                subject=subject,
                uid=None,
                permission=None,
                target="mcp-gateway",
                action=action,
                action_type="state_change",
                args_summary=(
                    f"stores={','.join(stores)} reason={reason} "
                    f"gone_since={datetime.fromtimestamp(since, tz=UTC).isoformat()} "
                    f"dry_run={str(dry_run).lower()}"
                ),
                timestamp=self._clock(),
                request_id=current_request_id(),
            )
        )
