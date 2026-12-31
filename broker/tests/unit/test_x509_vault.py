"""Tests for the Vault/OpenBao-backed x509 credential store (issue #112 follow-up).

``VaultX509Store`` persists, per subject, the Globus passphrase captured at
link time (the custodianship model chosen for hands-free renewal), the POSIX
identity every re-mint request needs, and the current proxy PEM with its
metadata — one KV-v2 record per x509 entry at
``{prefix}/{subject}/x509/{alias}`` over the shared ``VaultKV`` transport,
mirroring ``credentials/vault.py``'s VaultTokenStore layout and CAS
conventions. A fake Vault HTTP API is built with
``httpx2.MockTransport`` (same harness shape as ``test_oauth21_vault.py``).
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest
import structlog
from pydantic import SecretStr
from vault_fakes import FakeVault, make_vault_kv

from af_mcp_broker.credentials.x509_vault import VaultX509Store
from af_mcp_broker.vault_kv import VaultPathSegmentError

if TYPE_CHECKING:
    from pathlib import Path

KV_PATH_PREFIX = "mcp/x509"

SUBJECT = "kc-subject-123"
ALIAS = "atlas-x509"
RECORD_KEY = f"{SUBJECT}/x509/{ALIAS}"

_PEM = "-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n"
_DN = "/DC=ch/DC=cern/CN=Test User"
_VOMS_ATTRS = ["/atlas/Role=NULL", "/atlas"]


@pytest.fixture
def fake_vault() -> FakeVault:
    return FakeVault(key_prefix=KV_PATH_PREFIX)


@pytest.fixture
def store(fake_vault: FakeVault, sa_token_path: Path) -> VaultX509Store:
    vault_kv = make_vault_kv(fake_vault, sa_token_path)
    return VaultX509Store(vault_kv=vault_kv, kv_path_prefix=KV_PATH_PREFIX, alias=ALIAS)


async def _link(store: VaultX509Store, subject: str = SUBJECT) -> None:
    await store.store_link(
        subject,
        passphrase=SecretStr("hunter2-passphrase"),
        unixname="auser",
        uid=50123,
        gid=5000,
    )


async def _store_proxy(
    store: VaultX509Store,
    subject: str = SUBJECT,
    *,
    remaining: float = 3600.0,
    nickname: str | None = None,
) -> float:
    not_after = time.time() + remaining
    await store.store_proxy(
        subject,
        pem=_PEM,
        dn=_DN,
        voms_attributes=_VOMS_ATTRS,
        not_after=not_after,
        nickname=nickname,
    )
    return not_after


# ---------------------------------------------------------------------------
# Link half: store_link / get_link / path layout
# ---------------------------------------------------------------------------


class TestLink:
    async def test_get_link_returns_none_when_never_linked(self, store) -> None:
        assert await store.get_link(SUBJECT) is None

    async def test_store_link_roundtrips_passphrase_and_posix(self, store) -> None:
        await _link(store)
        link = await store.get_link(SUBJECT)
        assert link is not None
        assert link.passphrase is not None
        assert link.passphrase.get_secret_value() == "hunter2-passphrase"
        assert link.unixname == "auser"
        assert link.uid == 50123
        assert link.gid == 5000

    async def test_record_lives_at_prefix_subject_x509_alias(
        self, store, fake_vault
    ) -> None:
        await _link(store)
        assert list(fake_vault.entries) == [RECORD_KEY]

    async def test_passphrase_is_stored_revealed_not_masked(
        self, store, fake_vault
    ) -> None:
        """pydantic masks SecretStr as ********** on model_dump; persistence
        must store the real value (same reveal discipline as VaultTokenStore)."""
        await _link(store)
        stored = fake_vault.entries[RECORD_KEY]["data"]
        assert stored["passphrase"] == "hunter2-passphrase"

    async def test_relink_replaces_passphrase_and_clears_stale_proxy(
        self, store
    ) -> None:
        """A re-link means a possibly-new passphrase (the user changed their
        Globus password) — the previous proxy may no longer be re-mintable
        and must not survive the link."""
        await _link(store)
        await _store_proxy(store)
        await store.store_link(
            SUBJECT,
            passphrase=SecretStr("new-passphrase"),
            unixname="auser",
            uid=50123,
            gid=5000,
        )
        link = await store.get_link(SUBJECT)
        assert link is not None
        assert link.passphrase is not None
        assert link.passphrase.get_secret_value() == "new-passphrase"
        assert await store.get_proxy(SUBJECT) is None


# ---------------------------------------------------------------------------
# Proxy half: store_proxy / get_proxy expiry awareness
# ---------------------------------------------------------------------------


class TestProxy:
    async def test_get_proxy_returns_none_when_nothing_stored(self, store) -> None:
        assert await store.get_proxy(SUBJECT) is None

    async def test_store_proxy_roundtrips_pem_and_metadata(self, store) -> None:
        await _link(store)
        not_after = await _store_proxy(store)
        record = await store.get_proxy(SUBJECT)
        assert record is not None
        assert record.proxy_pem is not None
        assert record.proxy_pem.get_secret_value() == _PEM
        assert record.dn == _DN
        assert record.voms_attributes == _VOMS_ATTRS
        assert record.not_after == pytest.approx(not_after)

    async def test_store_proxy_preserves_the_link(self, store) -> None:
        await _link(store)
        await _store_proxy(store)
        link = await store.get_link(SUBJECT)
        assert link is not None
        assert link.passphrase is not None
        assert link.passphrase.get_secret_value() == "hunter2-passphrase"

    async def test_get_proxy_is_expiry_aware(self, store) -> None:
        await _link(store)
        await _store_proxy(store, remaining=-10.0)
        assert await store.get_proxy(SUBJECT) is None

    async def test_get_proxy_honors_min_remaining(self, store) -> None:
        await _link(store)
        await _store_proxy(store, remaining=100.0)
        assert await store.get_proxy(SUBJECT, min_remaining=300) is None
        assert await store.get_proxy(SUBJECT, min_remaining=50) is not None

    async def test_expired_proxy_does_not_hide_the_link(self, store) -> None:
        """An expired proxy with a stored passphrase is exactly the
        hands-free-renewal state: get_proxy says no, get_link still says yes."""
        await _link(store)
        await _store_proxy(store, remaining=-10.0)
        assert await store.get_proxy(SUBJECT) is None
        assert await store.get_link(SUBJECT) is not None

    async def test_records_are_per_subject(self, store) -> None:
        await _link(store, subject="someone-else")
        await _store_proxy(store, subject="someone-else")
        assert await store.get_proxy(SUBJECT) is None
        assert await store.get_link(SUBJECT) is None

    async def test_store_proxy_roundtrips_nickname(self, store) -> None:
        await _link(store)
        await _store_proxy(store, nickname="jdoe")
        record = await store.get_proxy(SUBJECT)
        assert record is not None
        assert record.nickname == "jdoe"

    async def test_store_proxy_null_nickname_round_trips(self, store) -> None:
        """A present-but-null nickname (VOMS attribute extraction failed for
        a real user) is a legitimate value the record must preserve, not a
        compat concern."""
        await _link(store)
        await _store_proxy(store, nickname=None)
        record = await store.get_proxy(SUBJECT)
        assert record is not None
        assert record.nickname is None


class TestClearProxy:
    async def test_clear_proxy_removes_proxy_but_keeps_the_link(self, store) -> None:
        """Proxy revocation (DELETE /v1/x509/proxy) must not unlink the
        identity — the passphrase stays so the next issue() renews
        hands-free."""
        await _link(store)
        await _store_proxy(store)
        await store.clear_proxy(SUBJECT)
        assert await store.get_proxy(SUBJECT) is None
        link = await store.get_link(SUBJECT)
        assert link is not None
        assert link.passphrase is not None
        assert link.passphrase.get_secret_value() == "hunter2-passphrase"

    async def test_clear_proxy_when_nothing_stored_is_a_noop(self, store) -> None:
        await store.clear_proxy(SUBJECT)  # must not raise
        assert await store.get_link(SUBJECT) is None


class TestClearPassphrase:
    async def test_clear_passphrase_keeps_the_proxy_and_posix_identity(
        self, store
    ) -> None:
        """Forgetting the passphrase must not touch the proxy: a still-valid
        proxy keeps working until it expires."""
        await _link(store)
        not_after = await _store_proxy(store)
        await store.clear_passphrase(SUBJECT)
        record = await store.get(SUBJECT)
        assert record is not None
        assert record.passphrase is None
        assert record.unixname == "auser"
        assert (record.uid, record.gid) == (50123, 5000)
        proxy = await store.get_proxy(SUBJECT)
        assert proxy is not None
        assert proxy.not_after == not_after

    async def test_clear_passphrase_ends_hands_free_renewal(self, store) -> None:
        """get_link (the renewal path's gate) answers None once the passphrase is gone."""
        await _link(store)
        await store.clear_passphrase(SUBJECT)
        assert await store.get_link(SUBJECT) is None

    async def test_clear_passphrase_removes_it_from_vault(
        self, store, fake_vault
    ) -> None:
        await _link(store)
        await store.clear_passphrase(SUBJECT)
        stored = fake_vault.entries[RECORD_KEY]["data"]
        assert stored["passphrase"] is None

    async def test_clear_passphrase_when_nothing_stored_is_a_noop(self, store) -> None:
        await store.clear_passphrase(SUBJECT)  # must not raise
        assert await store.get(SUBJECT) is None


# ---------------------------------------------------------------------------
# delete / unlink
# ---------------------------------------------------------------------------


class TestDelete:
    async def test_delete_removes_link_and_proxy(self, store, fake_vault) -> None:
        await _link(store)
        await _store_proxy(store)
        await store.delete(SUBJECT)
        assert await store.get_link(SUBJECT) is None
        assert await store.get_proxy(SUBJECT) is None
        assert fake_vault.entries == {}

    async def test_delete_is_idempotent(self, store, fake_vault) -> None:
        await store.delete(SUBJECT)  # never linked

        assert await store.get_link(SUBJECT) is None
        assert fake_vault.entries == {}

    async def test_relink_after_delete_succeeds(self, store) -> None:
        """delete() must destroy metadata (not soft-delete data) so the next
        store_link's cas=0 create succeeds — same reasoning as
        VaultKV.delete_metadata's docstring."""
        await _link(store)
        await store.delete(SUBJECT)
        await _link(store)
        link = await store.get_link(SUBJECT)
        assert link is not None
        assert link.unixname == "auser"


# ---------------------------------------------------------------------------
# CAS behavior
# ---------------------------------------------------------------------------


class TestCas:
    async def test_store_proxy_retries_on_cas_conflict(
        self, store, fake_vault, monkeypatch
    ) -> None:
        """A concurrent writer bumping the version between this store's read
        and write (cross-replica renewal race) must be absorbed by re-reading
        and retrying, not surfaced to the caller."""
        await _link(store)

        original_write_cas = store._vault_kv.write_cas
        raced = {"done": False}

        async def racing_write_cas(path, data, expected_version):
            if not raced["done"]:
                raced["done"] = True
                # Simulate another replica writing first: bump the stored
                # version so this call's expected_version is stale.
                entry = fake_vault.entries[RECORD_KEY]
                entry["version"] += 1
            return await original_write_cas(path, data, expected_version)

        monkeypatch.setattr(store._vault_kv, "write_cas", racing_write_cas)
        await _store_proxy(store)
        record = await store.get_proxy(SUBJECT)
        assert record is not None
        assert record.proxy_pem.get_secret_value() == _PEM


# ---------------------------------------------------------------------------
# Custody modes (remember=false): proxy persists, passphrase does not
# ---------------------------------------------------------------------------


class TestCustodyMode:
    async def _link_until_expiry(self, store: VaultX509Store) -> None:
        await store.store_link(
            SUBJECT, passphrase=None, unixname="auser", uid=50123, gid=5000
        )

    async def test_store_link_without_passphrase_stores_posix_only(
        self, store, fake_vault
    ) -> None:
        await self._link_until_expiry(store)
        stored = fake_vault.entries[RECORD_KEY]["data"]
        assert stored["passphrase"] is None
        assert stored["unixname"] == "auser"
        assert stored["uid"] == 50123

    async def test_get_link_returns_none_without_a_stored_passphrase(
        self, store
    ) -> None:
        """Renewal paths key off get_link — without a passphrase there is
        nothing to renew with, so the record must not read as a link."""
        await self._link_until_expiry(store)
        assert await store.get_link(SUBJECT) is None

    async def test_get_returns_none_when_nothing_stored(self, store) -> None:
        assert await store.get(SUBJECT) is None

    async def test_get_returns_the_record_regardless_of_halves(self, store) -> None:
        """link_status derives linked-until-expiry from the whole record in
        one read — get() must serve it even when get_link/get_proxy would
        both answer None."""
        await self._link_until_expiry(store)
        record = await store.get(SUBJECT)
        assert record is not None
        assert record.passphrase is None
        assert record.unixname == "auser"
        assert record.proxy_pem is None

    async def test_proxy_after_unremembered_link_round_trips(self, store) -> None:
        await self._link_until_expiry(store)
        await _store_proxy(store)
        record = await store.get_proxy(SUBJECT)
        assert record is not None
        assert record.passphrase is None
        assert record.proxy_pem is not None
        assert record.proxy_pem.get_secret_value() == _PEM

    async def test_unremembered_relink_clears_a_previously_stored_passphrase(
        self, store
    ) -> None:
        """Re-linking with remember=false is a custody downgrade the user
        chose: the previously stored passphrase must not survive it."""
        await _link(store)
        await _store_proxy(store)
        await self._link_until_expiry(store)
        record = await store.get(SUBJECT)
        assert record is not None
        assert record.passphrase is None
        # store_link semantics are unchanged: a (re-)link never keeps the
        # previous proxy either.
        assert record.proxy_pem is None


# ---------------------------------------------------------------------------
# One record per x509 entry (issue #761)
# ---------------------------------------------------------------------------

OTHER_ALIAS = "dune-x509"
LEGACY_KEY = f"{SUBJECT}/x509"


def _entry_store(
    fake_vault: FakeVault,
    sa_token_path: Path,
    alias: str,
    *,
    adopts_legacy_record: bool = False,
) -> VaultX509Store:
    """A store for one x509 entry, on its own ``VaultKV`` (as another replica, or another entry, would hold) over the shared *fake_vault*."""
    return VaultX509Store(
        vault_kv=make_vault_kv(fake_vault, sa_token_path),
        kv_path_prefix=KV_PATH_PREFIX,
        alias=alias,
        adopts_legacy_record=adopts_legacy_record,
    )


def _seed_legacy_record(fake_vault: FakeVault, *, passphrase: str) -> None:
    """Write a record where the store kept it before records were keyed by entry: ``{prefix}/{subject}/x509``."""
    fake_vault.entries[LEGACY_KEY] = {
        "data": {
            "passphrase": passphrase,
            "unixname": "auser",
            "uid": 50123,
            "gid": 5000,
            "proxy_pem": _PEM,
            "dn": _DN,
            "voms_attributes": _VOMS_ATTRS,
            "not_after": time.time() + 3600.0,
            "nickname": "auser",
        },
        "version": 4,
    }


class TestPerEntryRecords:
    async def test_two_entries_keep_separate_records(
        self, fake_vault, sa_token_path
    ) -> None:
        """Two x509 entries over one Vault must not overwrite each other's
        passphrase or proxy."""
        atlas = _entry_store(fake_vault, sa_token_path, ALIAS)
        dune = _entry_store(fake_vault, sa_token_path, OTHER_ALIAS)
        await atlas.store_link(
            SUBJECT, passphrase=SecretStr("atlas-pass"), unixname="auser", uid=1, gid=1
        )
        await dune.store_link(
            SUBJECT, passphrase=SecretStr("dune-pass"), unixname="auser", uid=1, gid=1
        )
        await dune.store_proxy(
            SUBJECT,
            pem="DUNE-PEM",
            dn=_DN,
            voms_attributes=["/dune"],
            not_after=time.time() + 3600.0,
            nickname=None,
        )

        atlas_link = await atlas.get_link(SUBJECT)
        dune_link = await dune.get_link(SUBJECT)
        assert atlas_link is not None
        assert dune_link is not None
        assert atlas_link.passphrase.get_secret_value() == "atlas-pass"
        assert dune_link.passphrase.get_secret_value() == "dune-pass"
        assert await atlas.get_proxy(SUBJECT) is None
        dune_proxy = await dune.get_proxy(SUBJECT)
        assert dune_proxy is not None
        assert dune_proxy.voms_attributes == ["/dune"]
        assert sorted(fake_vault.entries) == [
            f"{SUBJECT}/x509/{ALIAS}",
            f"{SUBJECT}/x509/{OTHER_ALIAS}",
        ]

    async def test_deleting_one_entry_keeps_the_other(
        self, fake_vault, sa_token_path
    ) -> None:
        atlas = _entry_store(fake_vault, sa_token_path, ALIAS)
        dune = _entry_store(fake_vault, sa_token_path, OTHER_ALIAS)
        await _link(atlas)
        await _link(dune)

        await dune.delete(SUBJECT)

        assert await atlas.get_link(SUBJECT) is not None
        assert await dune.get_link(SUBJECT) is None

    def test_an_unsafe_alias_is_refused(self, fake_vault, sa_token_path) -> None:
        with pytest.raises(VaultPathSegmentError):
            _entry_store(fake_vault, sa_token_path, "a/b")


class TestLegacyRecordMigration:
    async def test_the_default_entry_adopts_the_legacy_record(
        self, fake_vault, sa_token_path
    ) -> None:
        _seed_legacy_record(fake_vault, passphrase="legacy-pass")
        default = _entry_store(
            fake_vault, sa_token_path, ALIAS, adopts_legacy_record=True
        )

        with structlog.testing.capture_logs() as logs:
            link = await default.get_link(SUBJECT)

        assert link is not None
        assert link.passphrase.get_secret_value() == "legacy-pass"
        proxy = await default.get_proxy(SUBJECT)
        assert proxy is not None
        assert proxy.proxy_pem.get_secret_value() == _PEM
        assert list(fake_vault.entries) == [RECORD_KEY]
        assert [log for log in logs if log["event"].startswith("x509_store.")] == [
            {
                "event": "x509_store.legacy_record.migrated",
                "log_level": "info",
                "subject": SUBJECT,
                "alias": ALIAS,
            }
        ]

    async def test_another_entry_does_not_adopt_the_legacy_record(
        self, fake_vault, sa_token_path
    ) -> None:
        """A second VO's entry must never inherit the default entry's
        passphrase or proxy."""
        _seed_legacy_record(fake_vault, passphrase="legacy-pass")
        other = _entry_store(fake_vault, sa_token_path, OTHER_ALIAS)

        assert await other.get(SUBJECT) is None
        assert list(fake_vault.entries) == [LEGACY_KEY]

    async def test_a_write_to_the_default_entry_keeps_the_legacy_link(
        self, fake_vault, sa_token_path
    ) -> None:
        """A renewal's store_proxy merges into the adopted record, so the
        legacy passphrase survives the first write after an upgrade."""
        _seed_legacy_record(fake_vault, passphrase="legacy-pass")
        default = _entry_store(
            fake_vault, sa_token_path, ALIAS, adopts_legacy_record=True
        )

        await _store_proxy(default, nickname="fresh")

        link = await default.get_link(SUBJECT)
        assert link is not None
        assert link.passphrase.get_secret_value() == "legacy-pass"
        assert list(fake_vault.entries) == [RECORD_KEY]

    async def test_a_concurrent_migration_keeps_the_record_already_written(
        self, fake_vault, sa_token_path, monkeypatch
    ) -> None:
        """Two replicas migrating at once: the one that loses the create
        (cas=0) keeps the winner's record, including a write made after it,
        instead of overwriting it with the legacy copy."""
        _seed_legacy_record(fake_vault, passphrase="legacy-pass")
        replica_a = _entry_store(
            fake_vault, sa_token_path, ALIAS, adopts_legacy_record=True
        )
        replica_b = _entry_store(
            fake_vault, sa_token_path, ALIAS, adopts_legacy_record=True
        )
        original_write_cas = replica_a._vault_kv.write_cas

        async def raced_write_cas(path, data, expected_version):
            # Replica B migrates and then renews between A's read of the
            # legacy record and A's create of the new one.
            await replica_b.get(SUBJECT)
            await _store_proxy(replica_b, nickname="renewed-by-b")
            return await original_write_cas(path, data, expected_version)

        monkeypatch.setattr(replica_a._vault_kv, "write_cas", raced_write_cas)

        record = await replica_a.get(SUBJECT)

        assert record is not None
        assert record.nickname == "renewed-by-b"
        assert record.passphrase is not None
        assert record.passphrase.get_secret_value() == "legacy-pass"
        assert list(fake_vault.entries) == [RECORD_KEY]

    async def test_delete_removes_the_legacy_record_too(
        self, fake_vault, sa_token_path
    ) -> None:
        default = _entry_store(
            fake_vault, sa_token_path, ALIAS, adopts_legacy_record=True
        )
        await _link(default)
        _seed_legacy_record(fake_vault, passphrase="legacy-pass")

        await default.delete(SUBJECT)

        assert fake_vault.entries == {}

    async def test_another_entry_delete_leaves_the_legacy_record(
        self, fake_vault, sa_token_path
    ) -> None:
        other = _entry_store(fake_vault, sa_token_path, OTHER_ALIAS)
        await _link(other)
        _seed_legacy_record(fake_vault, passphrase="legacy-pass")

        await other.delete(SUBJECT)

        assert list(fake_vault.entries) == [LEGACY_KEY]
