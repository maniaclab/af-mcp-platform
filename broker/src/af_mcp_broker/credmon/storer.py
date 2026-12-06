"""One credmon sync cycle: push a per-(user, kind) broker top token into HTCondor's credd.

The broker never stores these tokens itself. Each cycle it mints a fresh
AF Broker Identity Token with aud ``{audience_prefix}{kind}`` (e.g.
``af-credmon/krb5``) and a long TTL, and hands it to credd as the OAuth
service credential ``{service_prefix}{kind}`` (e.g. ``af_krb5``) owned by
the user's POSIX unixname. credd writes it to ``<user>/af_krb5.top``; the
AP-side credmon presents it to ``POST /v1/credentials/krb5/redeem`` (which
accepts that audience when ``CREDMON_ENABLED`` -- see app.py) and writes
the redeemed credential to ``af_krb5.use`` for HTCondor to ship to jobs.

Revocation is by expiry plus the redeem endpoint's own live checks: a user
who unlinks stops getting new top tokens here, and their existing one stops
redeeming the moment the identity is gone. The storer also removes the
credd credential of a user who stops qualifying. credd answers only
per-user queries, so the storer keeps its own record of what it stored
(``StoredCredentialLedger``, in Vault) and checks every user in it again
each cycle, whether or not the kind's store still lists them.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import structlog
from pydantic import SecretStr

from af_mcp_broker.audit.logger import AuditRecord, write_audit
from af_mcp_broker.errors import BrokerError
from af_mcp_broker.logging import current_request_id
from af_mcp_broker.principal import Principal
from af_mcp_broker.principal_cache import (
    PrincipalRejectedError,
    PrincipalUnavailableError,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from af_mcp_broker.credentials.broker_issued import BrokerTokenIssuer
    from af_mcp_broker.principal_cache import PrincipalCache
    from af_mcp_broker.principal_directory import PrincipalAttributes

log = structlog.get_logger(__name__)


class CredentialStoreError(BrokerError):
    """The credential store (credd, via htcondor-api) rejected or failed a store call."""


class CredentialStoreClient(ABC):
    """Stores and removes an OAuth service credential in credd on behalf of a POSIX user."""

    @abstractmethod
    async def store_service_credential(
        self, *, user: str, service: str, credential: dict[str, str]
    ) -> None:
        """Store *credential* (JSON object) as *service* for *user*; raise ``CredentialStoreError`` on failure."""

    @abstractmethod
    async def remove_service_credential(self, *, user: str, service: str) -> None:
        """Remove *user*'s *service* credential (its ``.top`` and ``.use``); one already gone is not an error. Raise ``CredentialStoreError`` on failure."""


class StoredCredentialLedger(ABC):
    """Which credd credentials the storer may hold, shared by every replica and kept across restarts.

    The record is ``{kind: {unixname: subject}}``: credd keys a credential
    by unixname, and the subject is the user whose qualification decides
    whether it stays. It is a superset of what is in credd: the storer
    records a credential before storing it and forgets it only after
    removing it.
    """

    @abstractmethod
    async def read(self) -> dict[str, dict[str, str]]:
        """Return the record; empty before the first write."""

    @abstractmethod
    async def write(self, stored: dict[str, dict[str, str]]) -> None:
        """Replace the record."""


class SubjectSource(ABC):
    """Enumerates the subjects that may hold an identity of a given credmon kind."""

    @abstractmethod
    async def list_subjects(self, kind: str) -> list[str]:
        """Return candidate subjects for *kind* -- each is still checked with ``CredmonKind.is_linked``."""


@dataclass(frozen=True)
class CredmonKind:
    """A credential kind the credmon serves (``x509``/``krb5``/``servicex``), with the provider-owned linkage check and the access check for it.

    ``is_entitled`` answers from the principal's directory-resolved groups:
    whether the user is a platform member and holds a permission the kind's
    service requires (``factory.credmon_entitlement``).
    """

    name: str
    is_linked: Callable[[Principal], Awaitable[bool]]
    is_entitled: Callable[[Principal], bool]


@dataclass
class SyncReport:
    """Per-kind outcome counts of one ``CredmonStorer.run_once`` cycle."""

    started_at: float
    finished_at: float = 0.0
    stored: dict[str, int] = field(default_factory=dict)
    not_linked: dict[str, int] = field(default_factory=dict)
    skipped_no_posix: dict[str, int] = field(default_factory=dict)
    not_entitled: dict[str, int] = field(default_factory=dict)
    failed: dict[str, int] = field(default_factory=dict)
    removed: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Check:
    """Whether one subject qualifies for a kind.

    ``outcome`` is ``qualifies``, ``not_linked``, ``no_posix``,
    ``not_entitled``, or ``failed`` when there is no definite answer (the directory is
    unavailable). ``uid`` and ``unixname`` are the directory's, when it
    answered.
    """

    outcome: str
    uid: int | None = None
    unixname: str | None = None

    @classmethod
    def from_attrs(cls, outcome: str, attrs: PrincipalAttributes) -> _Check:
        return cls(outcome, uid=attrs.uid, unixname=attrs.unixname)


class CredmonStorer:
    """Mints and stores credmon top tokens for every linked subject, and removes the ones it stored for subjects who stopped qualifying, one cycle per ``run_once``."""

    def __init__(
        self,
        *,
        issuer: BrokerTokenIssuer,
        kinds: Sequence[CredmonKind],
        subjects: SubjectSource,
        principal_cache: PrincipalCache,
        client: CredentialStoreClient,
        ledger: StoredCredentialLedger,
        audience_prefix: str,
        service_prefix: str,
        top_token_ttl_seconds: int,
        user_domain: str,
    ) -> None:
        self._issuer = issuer
        self._kinds = list(kinds)
        self._subjects = subjects
        self._principal_cache = principal_cache
        self._client = client
        self._ledger = ledger
        self._audience_prefix = audience_prefix
        self._service_prefix = service_prefix
        self._ttl = top_token_ttl_seconds
        self._user_domain = user_domain

    @property
    def kind_names(self) -> list[str]:
        return [kind.name for kind in self._kinds]

    async def run_once(self) -> SyncReport:
        """Run one full sync cycle; per-subject failures are recorded, never raised."""
        report = SyncReport(started_at=time.time())
        ledger = await self._ledger.read()
        for kind in self._kinds:
            await self._sync_kind(kind, ledger, report)
        report.finished_at = time.time()
        log.info(
            "credmon_sync.completed",
            stored=report.stored,
            not_linked=report.not_linked,
            skipped_no_posix=report.skipped_no_posix,
            not_entitled=report.not_entitled,
            failed=report.failed,
            removed=report.removed,
            duration_seconds=round(report.finished_at - report.started_at, 3),
        )
        return report

    async def _sync_kind(
        self,
        kind: CredmonKind,
        ledger: dict[str, dict[str, str]],
        report: SyncReport,
    ) -> None:
        """Store *kind*'s top token for every qualifying subject, and remove it for every one in *ledger* that definitely no longer qualifies.

        *ledger* is the whole record; this kind's entry is updated in place
        and written back.
        """
        remembered = dict(ledger.get(kind.name, {}))
        subjects = await self._subjects.list_subjects(kind.name)
        # A user who unlinked has no record left in the kind's store, so the
        # subject source no longer lists them; the ledger still does.
        subjects += sorted(set(remembered.values()) - set(subjects))
        checks = {
            subject: await self._check(kind, subject, report) for subject in subjects
        }
        to_store = {
            check.unixname: subject
            for subject, check in checks.items()
            if check.outcome == "qualifies" and check.unixname is not None
        }

        # Record every credential before storing it: a store that fails may
        # still have reached credd, and a cycle can die part-way. Either way
        # the ledger already holds it, so a later cycle can remove it.
        stored = {**remembered, **to_store}
        await self._write_ledger(ledger, kind.name, stored)

        outcomes: Counter[str] = Counter()
        for subject, check in checks.items():
            if check.outcome == "qualifies" and check.unixname is not None:
                outcomes[
                    await self._store(kind, subject, check.uid, check.unixname, report)
                ] += 1
            else:
                outcomes[check.outcome] += 1
        for unixname, subject in remembered.items():
            check = checks[subject]
            # Kept when stored again this cycle (for this subject, or for
            # the one the unixname now belongs to), or when there is no
            # definite answer for the subject.
            if unixname in to_store or check.outcome == "failed":
                continue
            outcome = await self._remove(kind, subject, check.uid, unixname, report)
            outcomes[outcome] += 1
            if outcome == "removed":
                del stored[unixname]
        await self._write_ledger(ledger, kind.name, stored)

        report.stored[kind.name] = outcomes["stored"]
        if outcomes["not_linked"]:
            report.not_linked[kind.name] = outcomes["not_linked"]
        if outcomes["no_posix"]:
            report.skipped_no_posix[kind.name] = outcomes["no_posix"]
        if outcomes["not_entitled"]:
            report.not_entitled[kind.name] = outcomes["not_entitled"]
        if outcomes["failed"]:
            report.failed[kind.name] = outcomes["failed"]
        if outcomes["removed"]:
            report.removed[kind.name] = outcomes["removed"]

    async def _write_ledger(
        self, ledger: dict[str, dict[str, str]], kind: str, stored: dict[str, str]
    ) -> None:
        if ledger.get(kind, {}) == stored:
            return
        ledger[kind] = dict(stored)
        await self._ledger.write(ledger)

    async def _check(
        self, kind: CredmonKind, subject: str, report: SyncReport
    ) -> _Check:
        """Decide whether *subject* qualifies for *kind*; an ``is_linked`` that raises propagates, so nothing is stored or removed on it."""
        try:
            attrs = await self._principal_cache.get(subject)
        except PrincipalRejectedError:
            # Deleted or disabled in the directory: a definite answer, and
            # such a user can no longer redeem a top token anyway.
            return _Check("not_linked")
        except PrincipalUnavailableError as exc:
            report.errors.append(
                f"{kind.name}: directory unavailable for {subject}: {exc}"
            )
            return _Check("failed")
        if not attrs.unixname:
            return _Check.from_attrs("no_posix", attrs)

        principal = Principal(
            subject=subject,
            email=attrs.email,
            uid=attrs.uid,
            gid=attrs.gid,
            unixname=attrs.unixname,
            groups=list(attrs.groups),
            # No inbound request: this principal exists only to ask the
            # provider whether the identity is linked.
            raw_token=SecretStr(""),
        )
        # The groups came from the directory lookup above, so a failed
        # lookup never reaches this check.
        if not kind.is_entitled(principal):
            return _Check.from_attrs("not_entitled", attrs)
        if not await kind.is_linked(principal):
            return _Check.from_attrs("not_linked", attrs)
        return _Check.from_attrs("qualifies", attrs)

    async def _store(
        self,
        kind: CredmonKind,
        subject: str,
        uid: int | None,
        unixname: str,
        report: SyncReport,
    ) -> str:
        """Store *subject*'s top token for *kind* as *unixname*; return ``stored`` or ``failed``."""
        service = f"{self._service_prefix}{kind.name}"
        token, _ = self._issuer.mint(
            subject, f"{self._audience_prefix}{kind.name}", ttl_seconds=self._ttl
        )
        try:
            # credd only accepts the target user as user@domain
            # (store_cred.cpp: "not in user@domain format" -> code 8); it
            # keys the credential directory by the part before the '@'.
            await self._client.store_service_credential(
                user=f"{unixname}@{self._user_domain}",
                service=service,
                credential={"access_token": token},
            )
        except CredentialStoreError as exc:
            report.errors.append(f"{kind.name}: store failed for {unixname}: {exc}")
            await self._audit(
                subject,
                uid,
                service,
                action="credmon_top_token_store",
                summary=f"storing top token for {service!r} as user {unixname!r} failed",
                error=str(exc),
            )
            return "failed"
        await self._audit(
            subject,
            uid,
            service,
            action="credmon_top_token_store",
            summary=f"top token for {service!r} stored in credd as user {unixname!r}",
            error=None,
        )
        return "stored"

    async def _remove(
        self,
        kind: CredmonKind,
        subject: str,
        uid: int | None,
        unixname: str,
        report: SyncReport,
    ) -> str:
        """Remove the *kind* credential stored for *subject* as *unixname*; return ``removed`` or ``failed``."""
        service = f"{self._service_prefix}{kind.name}"
        try:
            await self._client.remove_service_credential(
                user=f"{unixname}@{self._user_domain}", service=service
            )
        except CredentialStoreError as exc:
            report.errors.append(f"{kind.name}: remove failed for {unixname}: {exc}")
            log.warning(
                "credmon.credential.remove_failed",
                subject=subject,
                uid=uid,
                unixname=unixname,
                kind=kind.name,
                target=service,
                error=str(exc),
            )
            await self._audit(
                subject,
                uid,
                service,
                action="credmon_top_token_remove",
                summary=f"removing {service!r} from credd for user {unixname!r} failed",
                error=str(exc),
            )
            return "failed"
        log.info(
            "credmon.credential.removed",
            subject=subject,
            uid=uid,
            unixname=unixname,
            kind=kind.name,
            target=service,
        )
        await self._audit(
            subject,
            uid,
            service,
            action="credmon_top_token_remove",
            summary=f"{service!r} removed from credd for user {unixname!r}",
            error=None,
        )
        return "removed"

    async def _audit(
        self,
        subject: str,
        uid: int | None,
        service: str,
        *,
        action: str,
        summary: str,
        error: str | None,
    ) -> None:
        await write_audit(
            AuditRecord(
                subject=subject,
                uid=uid,
                permission=None,
                target=service,
                action=action,
                action_type="state_change",
                args_summary=summary,
                timestamp=time.time(),
                request_id=current_request_id(),
                outcome="success" if error is None else "error",
                error=error,
            )
        )
