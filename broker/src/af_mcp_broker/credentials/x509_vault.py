"""Vault/OpenBao-backed x509 credential store (issue #112 follow-up).

Persists, per subject, everything the voms-token-service mint path needs to
renew a VOMS proxy with no user interaction:

* the Globus key **passphrase** captured at link time — the custodianship
  model chosen in issue #112's design discussion: the broker holds the
  passphrase so future proxies can be minted hands-free, instead of the
  broker ever touching the user's home directory;
* the **POSIX identity** (unixname/uid/gid) every mint request asserts —
  captured at link time because renewal paths (the redeem endpoint's
  hands-free re-mint) hold only a broker-token subject, not a live
  ``Principal``;
* the current **proxy PEM** and its dn/voms_attributes/not_after/nickname,
  served on redeem until it nears expiry.

One KV-v2 record per subject at ``{kv_path_prefix}/{subject}/x509``, over
the shared ``VaultKV`` transport — this module owns the path layout, the
record shape, and the ``SecretStr`` reveal/reload round trip, mirroring
``credentials/vault.py``'s ``VaultTokenStore``. Writes are read-modify-write
under KV-v2 CAS with a bounded retry: concurrent renewals across replicas
each produce an equally-valid proxy, so absorbing the version race by
re-reading and retrying is correct (last writer wins), unlike the oauth21
store where a lost refresh token makes the conflict caller-visible.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, SecretStr

from af_mcp_broker.credentials.cas import write_cas_retry
from af_mcp_broker.vault_kv import kv_path_segment

if TYPE_CHECKING:
    from collections.abc import Callable

    from af_mcp_broker.vault_kv import VaultKV


class StoredX509Credential(BaseModel):
    """The per-subject Vault record: link half (passphrase + POSIX identity) plus proxy half (PEM + metadata).

    Either half may be absent: a fresh link has no proxy yet, and a
    defensively-written proxy could exist without a link. ``SecretStr``
    keeps the passphrase and the bearer-equivalent PEM out of repr/logs;
    persistence reveals them explicitly (see ``_reveal_secrets``).
    """

    # Link half
    passphrase: SecretStr | None = None
    unixname: str | None = None
    uid: int | None = None
    gid: int | None = None

    # Proxy half
    proxy_pem: SecretStr | None = None
    dn: str | None = None
    voms_attributes: list[str] = Field(default_factory=list)
    not_after: float | None = None  # epoch seconds (UTC)
    # VOMS nickname attribute (issue #191) — the subject's CERN/Rucio
    # account, which AF unixnames do not match. The default here is the
    # record-shape kind of optional (no proxy has been minted into this
    # record yet), not wire-contract skew — a stored value's own None means
    # the mint genuinely returned a null (VOMS attribute extraction failed
    # for this user), which model_copy(update=...) in store_proxy() always
    # writes explicitly.
    nickname: str | None = None

    @property
    def has_link(self) -> bool:
        """Whether the link half is complete enough to re-mint from: passphrase plus the full POSIX identity the mint request asserts."""
        return (
            self.passphrase is not None
            and self.unixname is not None
            and self.uid is not None
            and self.gid is not None
        )

    def as_link(self) -> X509Link | None:
        """Return this record as an ``X509Link`` when its link half is complete, else None."""
        if not self.has_link:
            return None
        return X509Link.model_validate(self.model_dump())

    def as_proxy(self) -> X509Proxy | None:
        """Return this record as an ``X509Proxy`` when it holds a proxy, else None."""
        if self.proxy_pem is None or self.not_after is None:
            return None
        return X509Proxy.model_validate(self.model_dump())


class X509Link(StoredX509Credential):
    """A record whose link half is complete: the passphrase and the full POSIX identity a re-mint asserts are all present."""

    passphrase: SecretStr
    unixname: str
    uid: int
    gid: int


class X509Proxy(StoredX509Credential):
    """A record that holds a proxy: the PEM and its expiry are present."""

    proxy_pem: SecretStr
    not_after: float


class VaultX509Store:
    """Per-subject x509 link/proxy store backed by Vault/OpenBao KV-v2.

    Not thread-safe across processes (Vault's CAS semantics on the KV-v2
    write handle cross-replica races; ``VaultKV`` only guards its own
    in-process re-authentication with an ``asyncio.Lock``).
    """

    def __init__(self, *, vault_kv: VaultKV, kv_path_prefix: str) -> None:
        self._vault_kv = vault_kv
        self._kv_path_prefix = kv_path_prefix.strip("/")

    def _path(self, subject: str) -> str:
        return f"{self._kv_path_prefix}/{kv_path_segment(subject)}/x509"

    async def _read(self, subject: str) -> tuple[StoredX509Credential, int] | None:
        got = await self._vault_kv.get(self._path(subject))
        if got is None:
            return None
        data, version = got
        return StoredX509Credential.model_validate(data), version

    async def store_link(
        self,
        subject: str,
        *,
        passphrase: SecretStr | None,
        unixname: str,
        uid: int,
        gid: int,
    ) -> None:
        """Record *subject*'s Globus passphrase and POSIX identity.

        ``passphrase=None`` is the remember=false custody mode (the user
        declined passphrase storage at link time): the record carries only
        the POSIX identity, so hands-free renewal paths — which key off
        ``get_link`` — never fire, and the identity reads as linked only
        while the stored proxy is valid (see ``X509Provider.link_status``).

        Writes a fresh record: a (re-)link means a possibly-new passphrase
        (the user changed their Globus password) or a deliberate custody
        change, so neither any previously stored proxy — which may no
        longer be re-mintable — nor a previously stored passphrase survives
        it. The caller stores the freshly-minted proxy right after via
        ``store_proxy``.
        """
        record = StoredX509Credential(
            passphrase=passphrase, unixname=unixname, uid=uid, gid=gid
        )
        await self._write_cas_retry(subject, lambda _current: record)

    async def get(self, subject: str) -> StoredX509Credential | None:
        """Return *subject*'s record whatever its halves hold, or None.

        ``get_link``/``get_proxy`` each answer for one half; ``link_status``
        needs the whole record in one read to tell linked-with-renewal
        (passphrase stored) from linked-until-expiry (valid proxy, no
        passphrase) from unlinked.
        """
        got = await self._read(subject)
        if got is None:
            return None
        record, _version = got
        return record

    async def get_link(self, subject: str) -> X509Link | None:
        """Return the record when its link half is complete (passphrase + POSIX identity), else None."""
        got = await self._read(subject)
        if got is None:
            return None
        record, _version = got
        return record.as_link()

    async def store_proxy(
        self,
        subject: str,
        *,
        pem: str,
        dn: str,
        voms_attributes: list[str],
        not_after: float,
        nickname: str | None,
    ) -> None:
        """Merge a freshly-minted proxy into *subject*'s record, preserving the link half.

        ``nickname`` has no default (unlike the model field it feeds): the
        one production caller, ``X509Provider._store_minted_proxy``, always
        has a ``MintedProxy.nickname`` to pass, present or genuinely null.
        """

        def _merge(current: StoredX509Credential | None) -> StoredX509Credential:
            base = current if current is not None else StoredX509Credential()
            return base.model_copy(
                update={
                    "proxy_pem": SecretStr(pem),
                    "dn": dn,
                    "voms_attributes": list(voms_attributes),
                    "not_after": not_after,
                    "nickname": nickname,
                }
            )

        await self._write_cas_retry(subject, _merge)

    async def get_proxy(
        self, subject: str, min_remaining: float = 0.0
    ) -> X509Proxy | None:
        """Return the record when it holds a proxy with at least *min_remaining* seconds of validity left, else None.

        Expiry-aware by design: an expired (or nearly-expired) proxy is
        reported as absent so callers fall through to the hands-free
        renewal path instead of serving a credential the recipient cannot
        use.
        """
        got = await self._read(subject)
        if got is None:
            return None
        record, _version = got
        proxy = record.as_proxy()
        if proxy is None or proxy.not_after - time.time() < min_remaining:
            return None
        return proxy

    async def clear_proxy(self, subject: str) -> None:
        """Remove *subject*'s stored proxy while keeping the link half.

        Proxy revocation must not unlink the identity: the passphrase stays
        so the next issue() renews hands-free. A subject with no record at
        all is a no-op.
        """
        if await self._read(subject) is None:
            return

        def _clear(current: StoredX509Credential | None) -> StoredX509Credential:
            base = current if current is not None else StoredX509Credential()
            return base.model_copy(
                update={
                    "proxy_pem": None,
                    "dn": None,
                    "voms_attributes": [],
                    "not_after": None,
                }
            )

        await self._write_cas_retry(subject, _clear)

    async def clear_passphrase(self, subject: str) -> None:
        """Remove *subject*'s stored passphrase while keeping the proxy and POSIX identity.

        Ends hands-free renewal (``get_link`` answers None without a
        passphrase) but leaves any still-valid proxy to serve until it
        expires. A subject with no record at all is a no-op.
        """
        if await self._read(subject) is None:
            return

        def _clear(current: StoredX509Credential | None) -> StoredX509Credential:
            base = current if current is not None else StoredX509Credential()
            return base.model_copy(update={"passphrase": None})

        await self._write_cas_retry(subject, _clear)

    async def delete(self, subject: str) -> None:
        """Unlink *subject*: destroy the record — passphrase, proxy, and all KV-v2 version history."""
        await self._vault_kv.delete_metadata(self._path(subject))

    async def _write_cas_retry(
        self,
        subject: str,
        build: Callable[[StoredX509Credential | None], StoredX509Credential],
    ) -> None:
        """Read-modify-write *subject*'s record under CAS, absorbing version conflicts.

        See ``write_cas_retry`` for the retry policy and the module
        docstring for why last-writer-wins is correct here.
        """
        await write_cas_retry(
            self._vault_kv,
            self._path(subject),
            read=lambda: self._read(subject),
            build=build,
            reveal=_reveal_secrets,
        )


def _reveal_secrets(record: StoredX509Credential) -> dict[str, Any]:
    """Serialize *record* for Vault storage with ``SecretStr`` fields revealed.

    ``model_dump(mode="json")`` masks ``SecretStr`` fields as ``**********``
    — right for logs, wrong for persistence — so the secret values are read
    back out and substituted in before the payload is sent. On read,
    ``model_validate`` re-wraps the plain strings into ``SecretStr`` on its
    own (same round trip as ``credentials/vault.py``).
    """
    revealed = record.model_dump(mode="json")
    revealed["passphrase"] = (
        record.passphrase.get_secret_value() if record.passphrase is not None else None
    )
    revealed["proxy_pem"] = (
        record.proxy_pem.get_secret_value() if record.proxy_pem is not None else None
    )
    return revealed
