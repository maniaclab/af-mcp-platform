"""Unit tests for the HTCondor credmon storer (docs/credmon.md).

``CredmonStorer.run_once`` is one sync cycle: for every subject that has a
linked identity of a credmon kind and a POSIX unixname, mint a top token
(an AF Broker Identity Token with aud ``af-credmon/<kind>``) and push it to
credd -- through a ``CredentialStoreClient`` -- as service ``af_<kind>``
for that unixname. It remembers each credential it stored in a
``StoredCredentialLedger`` and removes the ones whose user stops
qualifying. These tests drive it with in-memory fakes; the htcondor-api
HTTP client is covered separately, and the last test drives the storer
through the Vault ledger and the htcondor-api client together.
"""

from __future__ import annotations

import base64
import json
from typing import TYPE_CHECKING, Any

import httpx2
import jwt
import pytest
from broker_issued_support import ISSUER_URL
from vault_fakes import FakeVault, make_vault_kv

from af_mcp_broker.credentials.broker_issued import BrokerTokenIssuer
from af_mcp_broker.credmon import storer as storer_module
from af_mcp_broker.credmon.htcondor_api import HTCondorApiCredentialStore
from af_mcp_broker.credmon.storer import (
    CredentialStoreClient,
    CredentialStoreError,
    CredmonKind,
    CredmonStorer,
    StoredCredentialLedger,
    SubjectSource,
)
from af_mcp_broker.credmon.vault import VaultStoredCredentialLedger

if TYPE_CHECKING:
    from pathlib import Path

    from af_mcp_broker.audit import AuditRecord
    from af_mcp_broker.principal import Principal

_TTL = 86400


class _FakeSubjects(SubjectSource):
    def __init__(self, by_kind: dict[str, list[str]]) -> None:
        self.by_kind = by_kind

    async def list_subjects(self, kind: str) -> list[str]:
        return list(self.by_kind.get(kind, []))


class _FakeStoreClient(CredentialStoreClient):
    def __init__(
        self,
        fail_for_users: set[str] | None = None,
        fail_remove_for_users: set[str] | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.removals: list[tuple[str, str]] = []
        self.fail_for_users = fail_for_users or set()
        self.fail_remove_for_users = fail_remove_for_users or set()

    async def store_service_credential(
        self, *, user: str, service: str, credential: dict[str, str]
    ) -> None:
        if user in self.fail_for_users:
            raise CredentialStoreError(f"credd rejected store for {user} (test)")
        self.calls.append({"user": user, "service": service, "credential": credential})

    async def remove_service_credential(self, *, user: str, service: str) -> None:
        if user in self.fail_remove_for_users:
            raise CredentialStoreError(f"credd rejected removal for {user} (test)")
        self.removals.append((user, service))


class _FakeLedger(StoredCredentialLedger):
    def __init__(self, stored: dict[str, dict[str, str]] | None = None) -> None:
        self.stored = stored or {}
        self.writes: list[dict[str, dict[str, str]]] = []

    async def read(self) -> dict[str, dict[str, str]]:
        return {kind: dict(users) for kind, users in self.stored.items()}

    async def write(self, stored: dict[str, dict[str, str]]) -> None:
        self.stored = {kind: dict(users) for kind, users in stored.items()}
        self.writes.append(self.stored)


def _linked(subjects: set[str]):  # type: ignore[no-untyped-def]
    async def _is_linked(principal: Principal) -> bool:
        return principal.subject in subjects

    return _is_linked


def _entitled_all(principal: Principal) -> bool:
    return True


def _entitled(subjects: set[str]):  # type: ignore[no-untyped-def]
    def _is_entitled(principal: Principal) -> bool:
        return principal.subject in subjects

    return _is_entitled


@pytest.fixture
def issuer(broker_signing_key_pem: bytes) -> BrokerTokenIssuer:
    return BrokerTokenIssuer(private_key_pem=broker_signing_key_pem, issuer=ISSUER_URL)


@pytest.fixture
def captured_audits(monkeypatch: pytest.MonkeyPatch) -> list[AuditRecord]:
    records: list[AuditRecord] = []

    async def _fake_write_audit(record: AuditRecord) -> None:
        records.append(record)

    monkeypatch.setattr(storer_module, "write_audit", _fake_write_audit)
    return records


def _storer(
    issuer: BrokerTokenIssuer,
    principal_cache: Any,
    *,
    kinds: list[CredmonKind],
    subjects: dict[str, list[str]],
    client: CredentialStoreClient,
    ledger: StoredCredentialLedger | None = None,
) -> CredmonStorer:
    return CredmonStorer(
        issuer=issuer,
        kinds=kinds,
        subjects=_FakeSubjects(subjects),
        principal_cache=principal_cache,
        client=client,
        ledger=ledger if ledger is not None else _FakeLedger(),
        audience_prefix="af-credmon/",
        service_prefix="af_",
        top_token_ttl_seconds=_TTL,
        user_domain="af.example.org",
    )


async def test_stores_top_token_for_linked_subject_with_unixname(
    issuer, static_principal_cache, captured_audits
) -> None:
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {
        "uid": 1001,
        "gid": 1001,
        "unixname": "alice",
    }
    client = _FakeStoreClient()
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked({"sub-a"}), _entitled_all)],
        subjects={"krb5": ["sub-a"]},
        client=client,
    )

    report = await storer.run_once()

    assert report.stored == {"krb5": 1}
    assert len(client.calls) == 1
    call = client.calls[0]
    # credd requires user@domain (store_cred.cpp: "not in user@domain format").
    assert call["user"] == "alice@af.example.org"
    assert call["service"] == "af_krb5"
    claims = issuer.verify(call["credential"]["access_token"])
    assert claims is not None
    assert claims["sub"] == "sub-a"
    assert claims["aud"] == "af-credmon/krb5"
    assert claims["exp"] - claims["iat"] == _TTL
    # The audit line records who/what, never the token itself.
    assert len(captured_audits) == 1
    assert captured_audits[0].outcome == "success"
    assert captured_audits[0].subject == "sub-a"
    assert call["credential"]["access_token"] not in captured_audits[0].args_summary


async def test_each_kind_gets_its_own_audience(
    issuer, static_principal_cache, captured_audits
) -> None:
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"unixname": "alice"}
    client = _FakeStoreClient()
    storer = _storer(
        issuer,
        cache,
        kinds=[
            CredmonKind("krb5", _linked({"sub-a"}), _entitled_all),
            CredmonKind("x509", _linked({"sub-a"}), _entitled_all),
        ],
        subjects={"krb5": ["sub-a"], "x509": ["sub-a"]},
        client=client,
    )

    report = await storer.run_once()

    assert report.stored == {"krb5": 1, "x509": 1}
    by_service = {c["service"]: c for c in client.calls}
    assert set(by_service) == {"af_krb5", "af_x509"}
    for kind in ("krb5", "x509"):
        token = by_service[f"af_{kind}"]["credential"]["access_token"]
        assert jwt.decode(token, options={"verify_signature": False})["aud"] == (
            f"af-credmon/{kind}"
        )


async def test_skips_subject_without_unixname(
    issuer, static_principal_cache, captured_audits
) -> None:
    """credd keys credentials by the POSIX owner of the job -- a subject with
    no unixname has no condor user to store for."""
    cache, _ = static_principal_cache
    client = _FakeStoreClient()
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked({"sub-a"}), _entitled_all)],
        subjects={"krb5": ["sub-a"]},
        client=client,
    )

    report = await storer.run_once()

    assert client.calls == []
    assert report.stored == {"krb5": 0}
    assert report.skipped_no_posix == {"krb5": 1}


async def test_skips_subject_whose_identity_is_not_linked(
    issuer, static_principal_cache, captured_audits
) -> None:
    """A Vault record can outlive a usable link (e.g. an expired proxy with no
    stored passphrase) -- the provider's own is_linked is authoritative."""
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"unixname": "alice"}
    client = _FakeStoreClient()
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked(set()), _entitled_all)],
        subjects={"krb5": ["sub-a"]},
        client=client,
    )

    report = await storer.run_once()

    assert client.calls == []
    assert report.not_linked == {"krb5": 1}


async def test_store_failure_is_isolated_to_that_subject(
    issuer, static_principal_cache, captured_audits
) -> None:
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"unixname": "alice"}
    directory.posix_by_subject["sub-b"] = {"unixname": "bob"}
    client = _FakeStoreClient(fail_for_users={"alice@af.example.org"})
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked({"sub-a", "sub-b"}), _entitled_all)],
        subjects={"krb5": ["sub-a", "sub-b"]},
        client=client,
    )

    report = await storer.run_once()

    assert [c["user"] for c in client.calls] == ["bob@af.example.org"]
    assert report.stored == {"krb5": 1}
    assert report.failed == {"krb5": 1}
    assert any("alice" in err for err in report.errors)
    outcomes = sorted(r.outcome for r in captured_audits)
    assert outcomes == ["error", "success"]


async def test_directory_outage_for_one_subject_is_isolated(
    issuer, static_principal_cache, captured_audits
) -> None:
    cache, directory = static_principal_cache
    directory.unavailable_subjects.add("sub-a")
    directory.posix_by_subject["sub-b"] = {"unixname": "bob"}
    client = _FakeStoreClient()
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked({"sub-a", "sub-b"}), _entitled_all)],
        subjects={"krb5": ["sub-a", "sub-b"]},
        client=client,
    )

    report = await storer.run_once()

    assert [c["user"] for c in client.calls] == ["bob@af.example.org"]
    assert report.failed == {"krb5": 1}


# ---------------------------------------------------------------------------
# Removing the credential of a user who stops qualifying
# ---------------------------------------------------------------------------


async def test_remembers_each_credential_it_stores(
    issuer, static_principal_cache, captured_audits
) -> None:
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"unixname": "alice"}
    ledger = _FakeLedger()
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked({"sub-a"}), _entitled_all)],
        subjects={"krb5": ["sub-a"]},
        client=_FakeStoreClient(),
        ledger=ledger,
    )

    await storer.run_once()

    assert ledger.stored == {"krb5": {"alice": "sub-a"}}


async def test_removes_credential_of_user_who_unlinked(
    issuer, static_principal_cache, captured_audits
) -> None:
    """Unlinking deletes the user's record from the kind's store, so the
    subject source no longer lists them: the ledger is what brings them back
    for a check."""
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"uid": 1001, "unixname": "alice"}
    client = _FakeStoreClient()
    ledger = _FakeLedger({"krb5": {"alice": "sub-a"}})
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked(set()), _entitled_all)],
        subjects={"krb5": []},
        client=client,
        ledger=ledger,
    )

    report = await storer.run_once()

    assert client.removals == [("alice@af.example.org", "af_krb5")]
    assert client.calls == []
    assert report.removed == {"krb5": 1}
    assert report.not_linked == {"krb5": 1}
    assert ledger.stored == {"krb5": {}}
    assert [(r.action, r.outcome, r.subject, r.uid) for r in captured_audits] == [
        ("credmon_top_token_remove", "success", "sub-a", 1001)
    ]


async def test_removes_credential_of_listed_user_who_is_no_longer_linked(
    issuer, static_principal_cache, captured_audits
) -> None:
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"unixname": "alice"}
    client = _FakeStoreClient()
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("x509", _linked(set()), _entitled_all)],
        subjects={"x509": ["sub-a"]},
        client=client,
        ledger=_FakeLedger({"x509": {"alice": "sub-a"}}),
    )

    report = await storer.run_once()

    assert client.removals == [("alice@af.example.org", "af_x509")]
    assert report.removed == {"x509": 1}


async def test_removes_credential_under_remembered_unixname_when_user_loses_it(
    issuer, static_principal_cache, captured_audits
) -> None:
    """The directory no longer has a unixname for the user, so the one the
    credential was stored under comes from the ledger."""
    cache, _ = static_principal_cache
    client = _FakeStoreClient()
    ledger = _FakeLedger({"krb5": {"alice": "sub-a"}})
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked({"sub-a"}), _entitled_all)],
        subjects={"krb5": ["sub-a"]},
        client=client,
        ledger=ledger,
    )

    report = await storer.run_once()

    assert client.removals == [("alice@af.example.org", "af_krb5")]
    assert report.skipped_no_posix == {"krb5": 1}
    assert report.removed == {"krb5": 1}
    assert ledger.stored == {"krb5": {}}


async def test_removes_credential_of_user_disabled_in_the_directory(
    issuer, static_principal_cache, captured_audits
) -> None:
    """A deleted or disabled user is a definite answer, not an outage."""
    cache, directory = static_principal_cache
    directory.disabled_subjects.add("sub-a")
    client = _FakeStoreClient()
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked({"sub-a"}), _entitled_all)],
        subjects={"krb5": ["sub-a"]},
        client=client,
        ledger=_FakeLedger({"krb5": {"alice": "sub-a"}}),
    )

    report = await storer.run_once()

    assert client.removals == [("alice@af.example.org", "af_krb5")]
    assert report.not_linked == {"krb5": 1}
    assert report.removed == {"krb5": 1}
    assert report.failed == {}


async def test_keeps_credential_while_the_directory_is_unavailable(
    issuer, static_principal_cache, captured_audits
) -> None:
    cache, directory = static_principal_cache
    directory.unavailable_subjects.add("sub-a")
    client = _FakeStoreClient()
    ledger = _FakeLedger({"krb5": {"alice": "sub-a"}})
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked(set()), _entitled_all)],
        subjects={"krb5": []},
        client=client,
        ledger=ledger,
    )

    report = await storer.run_once()

    assert client.removals == []
    assert report.failed == {"krb5": 1}
    assert ledger.stored == {"krb5": {"alice": "sub-a"}}


async def test_keeps_credential_when_the_link_check_errors(
    issuer, static_principal_cache, captured_audits
) -> None:
    """A failing ``is_linked`` (Vault unreachable) aborts the cycle as before;
    nothing is removed and the ledger still holds the credential."""
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"unixname": "alice"}

    async def _vault_down(principal: Principal) -> bool:
        raise RuntimeError("vault unreachable (test)")

    client = _FakeStoreClient()
    ledger = _FakeLedger({"krb5": {"alice": "sub-a"}})
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _vault_down, _entitled_all)],
        subjects={"krb5": []},
        client=client,
        ledger=ledger,
    )

    with pytest.raises(RuntimeError, match="vault unreachable"):
        await storer.run_once()

    assert client.removals == []
    assert ledger.stored == {"krb5": {"alice": "sub-a"}}


async def test_does_not_store_for_a_linked_user_who_is_not_entitled(
    issuer, static_principal_cache, captured_audits
) -> None:
    """Not a platform member, or without the permission the kind's service
    requires: the link alone does not qualify the user."""
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"unixname": "alice"}
    client = _FakeStoreClient()
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked({"sub-a"}), _entitled(set()))],
        subjects={"krb5": ["sub-a"]},
        client=client,
    )

    report = await storer.run_once()

    assert client.calls == []
    assert report.stored == {"krb5": 0}
    assert report.not_entitled == {"krb5": 1}


async def test_removes_credential_of_user_who_lost_entitlement(
    issuer, static_principal_cache, captured_audits
) -> None:
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"unixname": "alice"}
    client = _FakeStoreClient()
    ledger = _FakeLedger({"krb5": {"alice": "sub-a"}})
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked({"sub-a"}), _entitled(set()))],
        subjects={"krb5": ["sub-a"]},
        client=client,
        ledger=ledger,
    )

    report = await storer.run_once()

    assert client.removals == [("alice@af.example.org", "af_krb5")]
    assert report.removed == {"krb5": 1}
    assert ledger.stored == {"krb5": {}}


async def test_entitlement_is_checked_against_the_directorys_groups(
    issuer, static_principal_cache, captured_audits
) -> None:
    """The predicate sees the groups the directory resolved, not a token's."""
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"unixname": "alice"}
    directory.groups_by_subject["sub-a"] = ["af-users"]
    seen: list[list[str]] = []

    def _record_groups(principal: Principal) -> bool:
        seen.append(list(principal.groups))
        return True

    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked({"sub-a"}), _record_groups)],
        subjects={"krb5": ["sub-a"]},
        client=_FakeStoreClient(),
    )

    await storer.run_once()

    assert seen == [["af-users"]]


async def test_keeps_credential_when_the_group_lookup_fails(
    issuer, static_principal_cache, captured_audits
) -> None:
    """Groups come from the same directory lookup; when it fails, the
    entitlement is never evaluated and nothing is removed."""
    cache, directory = static_principal_cache
    directory.unavailable_subjects.add("sub-a")
    client = _FakeStoreClient()
    ledger = _FakeLedger({"krb5": {"alice": "sub-a"}})
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked({"sub-a"}), _entitled(set()))],
        subjects={"krb5": ["sub-a"]},
        client=client,
        ledger=ledger,
    )

    report = await storer.run_once()

    assert client.removals == []
    assert report.failed == {"krb5": 1}
    assert ledger.stored == {"krb5": {"alice": "sub-a"}}


async def test_never_removes_a_credential_it_did_not_store(
    issuer, static_principal_cache, captured_audits
) -> None:
    """Only users in the ledger are removed: a listed user who is not linked
    and was never stored for gets no delete call."""
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"unixname": "alice"}
    client = _FakeStoreClient()
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked(set()), _entitled_all)],
        subjects={"krb5": ["sub-a"]},
        client=client,
        ledger=_FakeLedger(),
    )

    report = await storer.run_once()

    assert client.removals == []
    assert report.removed == {}


async def test_leaves_ledger_entries_of_kinds_it_does_not_sync(
    issuer, static_principal_cache, captured_audits
) -> None:
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"unixname": "alice"}
    client = _FakeStoreClient()
    ledger = _FakeLedger({"x509": {"bob": "sub-b"}})
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked({"sub-a"}), _entitled_all)],
        subjects={"krb5": ["sub-a"]},
        client=client,
        ledger=ledger,
    )

    await storer.run_once()

    assert client.removals == []
    assert ledger.stored == {"x509": {"bob": "sub-b"}, "krb5": {"alice": "sub-a"}}


async def test_failed_removal_is_kept_and_retried_next_cycle(
    issuer, static_principal_cache, captured_audits
) -> None:
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"unixname": "alice"}
    ledger = _FakeLedger({"krb5": {"alice": "sub-a"}})
    failing = _FakeStoreClient(fail_remove_for_users={"alice@af.example.org"})
    kinds = [CredmonKind("krb5", _linked(set()), _entitled_all)]

    report = await _storer(
        issuer,
        cache,
        kinds=kinds,
        subjects={"krb5": []},
        client=failing,
        ledger=ledger,
    ).run_once()

    assert report.failed == {"krb5": 1}
    assert report.removed == {}
    assert any("remove failed for alice" in err for err in report.errors)
    assert ledger.stored == {"krb5": {"alice": "sub-a"}}
    assert captured_audits[-1].outcome == "error"

    working = _FakeStoreClient()
    await _storer(
        issuer,
        cache,
        kinds=kinds,
        subjects={"krb5": []},
        client=working,
        ledger=ledger,
    ).run_once()

    assert working.removals == [("alice@af.example.org", "af_krb5")]
    assert ledger.stored == {"krb5": {}}


async def test_ledger_records_a_credential_before_storing_it(
    issuer, static_principal_cache, captured_audits
) -> None:
    """A store that fails may still have reached credd, and a cycle can die
    part-way: the ledger is written before any store, so it never misses a
    credential that may exist."""
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"unixname": "alice"}
    ledger = _FakeLedger()
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked({"sub-a"}), _entitled_all)],
        subjects={"krb5": ["sub-a"]},
        client=_FakeStoreClient(fail_for_users={"alice@af.example.org"}),
        ledger=ledger,
    )

    report = await storer.run_once()

    assert report.failed == {"krb5": 1}
    assert ledger.writes[0] == {"krb5": {"alice": "sub-a"}}
    assert ledger.stored == {"krb5": {"alice": "sub-a"}}


async def test_changed_unixname_removes_the_credential_under_the_old_one(
    issuer, static_principal_cache, captured_audits
) -> None:
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"unixname": "alice"}
    client = _FakeStoreClient()
    ledger = _FakeLedger({"krb5": {"alice-old": "sub-a"}})
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked({"sub-a"}), _entitled_all)],
        subjects={"krb5": ["sub-a"]},
        client=client,
        ledger=ledger,
    )

    report = await storer.run_once()

    assert [c["user"] for c in client.calls] == ["alice@af.example.org"]
    assert client.removals == [("alice-old@af.example.org", "af_krb5")]
    assert report.stored == {"krb5": 1}
    assert report.removed == {"krb5": 1}
    assert ledger.stored == {"krb5": {"alice": "sub-a"}}


async def test_unixname_now_stored_for_another_user_is_not_removed(
    issuer, static_principal_cache, captured_audits
) -> None:
    """A unixname handed from a disabled user to a new one: the new user's
    store replaces the credential, so it must not be deleted."""
    cache, directory = static_principal_cache
    directory.disabled_subjects.add("sub-old")
    directory.posix_by_subject["sub-new"] = {"unixname": "alice"}
    client = _FakeStoreClient()
    ledger = _FakeLedger({"krb5": {"alice": "sub-old"}})
    storer = _storer(
        issuer,
        cache,
        kinds=[CredmonKind("krb5", _linked({"sub-new"}), _entitled_all)],
        subjects={"krb5": ["sub-new"]},
        client=client,
        ledger=ledger,
    )

    await storer.run_once()

    assert [c["user"] for c in client.calls] == ["alice@af.example.org"]
    assert client.removals == []
    assert ledger.stored == {"krb5": {"alice": "sub-new"}}


class _FakeHTCondorApi:
    """htcondor-api in front of credd, holding each user's ``<service>.top`` as credd does: keyed by the user part before the ``@``."""

    def __init__(self) -> None:
        self.files: dict[tuple[str, str], str] = {}

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        service = request.url.path.removeprefix("/api/v1/creds/service/")
        if request.method == "POST":
            body = json.loads(request.content)
            user = body["user"].split("@")[0]
            self.files[(user, service)] = base64.b64decode(body["credential"]).decode()
            return httpx2.Response(201, json={"exists": True})
        if request.method == "DELETE":
            user = request.url.params["user"].split("@")[0]
            # credd unlinks .top and .use and answers success either way.
            self.files.pop((user, service), None)
            return httpx2.Response(200, json={"deleted": True})
        return httpx2.Response(405)


async def test_restarted_storer_removes_credential_stored_before_the_restart(
    issuer,
    static_principal_cache,
    captured_audits,
    sa_token_path: Path,
    tmp_path: Path,
) -> None:
    """One storer stores through htcondor-api and records it in Vault; a
    fresh storer (a restarted replica, nothing in memory) reads the Vault
    ledger and removes the credential once the user has unlinked."""
    cache, directory = static_principal_cache
    directory.posix_by_subject["sub-a"] = {"unixname": "alice"}
    fake_vault = FakeVault()
    credd = _FakeHTCondorApi()
    token_file = tmp_path / "token"
    token_file.write_text("storer-idtoken\n")
    linked = {"sub-a"}

    def _wired_storer() -> CredmonStorer:
        return _storer(
            issuer,
            cache,
            kinds=[CredmonKind("krb5", _linked(linked), _entitled_all)],
            subjects={"krb5": sorted(linked)},
            client=HTCondorApiCredentialStore(
                api_url="https://htcondor-api.af.example.org",
                token_file=token_file,
                http_client=httpx2.AsyncClient(
                    transport=httpx2.MockTransport(credd.handle)
                ),
            ),
            ledger=VaultStoredCredentialLedger(
                make_vault_kv(fake_vault, sa_token_path), kv_path_prefix="mcp/credmon"
            ),
        )

    await _wired_storer().run_once()
    assert set(credd.files) == {("alice", "af_krb5")}

    linked.clear()
    report = await _wired_storer().run_once()

    assert credd.files == {}
    assert report.removed == {"krb5": 1}
    assert fake_vault.entries["mcp/credmon/stored"]["data"] == {"krb5": {}}
