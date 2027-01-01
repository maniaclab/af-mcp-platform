"""One offboarding pass (``OffboardingSweep``, issue #751) over Vault-backed stores on a ``FakeVault``, with a fake directory.

Covers what a pass removes, and when: a departed subject's credentials, PATs
and MCP client approvals go once the grace window has run out, never in a dry
run, never while the directory cannot answer, and never for a subject who
came back.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx2
import pytest
import structlog.testing
from offboarding_support import (
    ALL_HELD,
    DAY,
    KV_PATHS,
    NOTHING_HELD,
    OAUTH21_ALIAS,
    REVOCATION_ENDPOINT,
    X509_ALIASES,
    holdings,
    seed_linked_user,
    seed_principal_cache_record,
)
from vault_fakes import FakeVault, make_vault_kv

from af_mcp_broker.client_authorizations import VaultClientAuthorizationBackend
from af_mcp_broker.config import Settings
from af_mcp_broker.credentials.krb5_vault import Krb5VaultStore
from af_mcp_broker.credentials.oauth21 import OAuth21Provider
from af_mcp_broker.credentials.servicex_vault import VaultServiceXStore
from af_mcp_broker.credentials.vault import VaultTokenStore
from af_mcp_broker.credentials.x509_vault import VaultX509Store
from af_mcp_broker.offboarding.sweep import (
    GoneSinceRecord,
    OffboardingStores,
    OffboardingSweep,
)
from af_mcp_broker.principal_cache import VaultPrincipalCacheBackend
from af_mcp_broker.principal_directory import (
    PrincipalAttributes,
    PrincipalDirectory,
    PrincipalDisabledError,
)
from af_mcp_broker.token_registry import TokenRegistry, VaultTokenRegistryBackend
from af_mcp_broker.vault_kv import VaultError, VaultKV

if TYPE_CHECKING:
    from pathlib import Path

NOW = 1_800_000_000.0
GONE_SINCE = f"{KV_PATHS.offboarding}/gone-since"
LEAVER = "sub-leaver"
STAYER = "sub-stayer"


class _Directory(PrincipalDirectory):
    """Answers ``disabled`` for the subjects in ``gone``, raises for those in ``failing``, and a member for the rest."""

    def __init__(self) -> None:
        self.gone: set[str] = set()
        self.failing: set[str] = set()

    async def resolve(self, principal_id: str) -> PrincipalAttributes:
        if principal_id in self.failing:
            raise httpx2.ConnectError("keycloak unreachable")
        if principal_id in self.gone:
            raise PrincipalDisabledError(principal_id)
        return PrincipalAttributes(
            uid=None, gid=None, unixname=None, groups=["af-users"], email=""
        )


class _Revocations:
    """The oauth21 backend's RFC 7009 endpoint: records each revoked token."""

    def __init__(self) -> None:
        self.tokens: list[str] = []

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        assert str(request.url) == REVOCATION_ENDPOINT
        self.tokens.append(dict(httpx2.QueryParams(request.content.decode()))["token"])
        return httpx2.Response(200, request=request)


def _stores(vault_kv: VaultKV, revocations: _Revocations) -> OffboardingStores:
    token_store = VaultTokenStore(vault_kv=vault_kv, kv_path_prefix=KV_PATHS.tokens)
    return OffboardingStores(
        vault_kv=vault_kv,
        kv_paths=KV_PATHS,
        oauth21={
            OAUTH21_ALIAS: OAuth21Provider(
                alias=OAUTH21_ALIAS,
                targets=frozenset({"indico"}),
                authorization_endpoint="https://indico.invalid/oauth/authorize",
                token_endpoint="https://indico.invalid/oauth/token",
                issuer="https://indico.invalid",
                scope="read:legacy_api",
                store=token_store,
                client_id="https://mcp.example.com/.well-known/cimd",
                revocation_endpoint=REVOCATION_ENDPOINT,
                http_client=httpx2.AsyncClient(
                    transport=httpx2.MockTransport(revocations.handle)
                ),
            )
        },
        token_store=token_store,
        x509={
            alias: VaultX509Store(
                vault_kv=vault_kv,
                kv_path_prefix=KV_PATHS.x509,
                alias=alias,
                adopts_legacy_record=True,
            )
            for alias in X509_ALIASES
        },
        krb5=Krb5VaultStore(vault_kv=vault_kv, kv_path_prefix=KV_PATHS.krb5),
        servicex=VaultServiceXStore(
            vault_kv=vault_kv, kv_path_prefix=KV_PATHS.servicex
        ),
        token_registry=TokenRegistry(
            VaultTokenRegistryBackend(
                vault_kv=vault_kv, kv_path_prefix=KV_PATHS.token_registry
            )
        ),
        client_authorizations=VaultClientAuthorizationBackend(
            vault_kv=vault_kv, kv_path_prefix=KV_PATHS.client_authorizations
        ),
        principal_cache=VaultPrincipalCacheBackend(
            vault_kv=vault_kv, kv_path_prefix=KV_PATHS.principal_cache
        ),
    )


class _Harness:
    def __init__(self, vault_kv: VaultKV, fake: FakeVault) -> None:
        self.vault_kv = vault_kv
        self.fake = fake
        self.directory = _Directory()
        self.revocations = _Revocations()
        self.stores = _stores(vault_kv, self.revocations)

    def sweep(self, *, dry_run: bool, grace_days: int = 14) -> OffboardingSweep:
        return OffboardingSweep(
            stores=self.stores,
            directory=self.directory,
            record=GoneSinceRecord(self.vault_kv, kv_path_prefix=KV_PATHS.offboarding),
            settings=Settings(
                _env_file=None,
                offboarding_dry_run=dry_run,
                offboarding_grace_days=grace_days,
            ),
            clock=lambda: NOW,
        )

    def gone_since(self) -> dict[str, float]:
        entry = self.fake.entries.get(GONE_SINCE)
        return entry["data"] if entry is not None else {}

    def set_gone_since(self, record: dict[str, float]) -> None:
        self.fake.entries[GONE_SINCE] = {"data": record, "version": 1}


@pytest.fixture
async def harness(sa_token_path: Path) -> _Harness:
    fake = FakeVault()
    vault_kv = make_vault_kv(fake, sa_token_path)
    await seed_linked_user(vault_kv, LEAVER)
    await seed_linked_user(vault_kv, STAYER)
    return _Harness(vault_kv, fake)


async def test_the_inventory_lists_every_store_a_subject_holds(
    harness: _Harness,
) -> None:
    inventory = await harness.stores.inventory()

    assert inventory[LEAVER] == [
        "client-authorizations",
        "krb5",
        "principal-cache",
        "servicex",
        "token-registry",
        f"tokens/{OAUTH21_ALIAS}",
        "x509",
    ]
    assert set(inventory) == {LEAVER, STAYER}


@pytest.mark.parametrize(
    "path",
    [
        f"{KV_PATHS.x509}/sub-x509-only/x509/{X509_ALIASES[1]}",
        f"{KV_PATHS.x509}/sub-x509-only/x509",
    ],
    ids=["entry-record", "record-without-alias"],
)
async def test_a_single_x509_record_makes_a_candidate(
    harness: _Harness, path: str
) -> None:
    """Listing the x509 prefix finds the subject whether its record sits under an entry's alias or in the layout without one."""
    await harness.vault_kv.write_cas(path, {"unixname": "someone"}, None)

    inventory = await harness.stores.inventory()

    assert inventory["sub-x509-only"] == ["x509"]


async def test_a_departure_inside_the_window_removes_nothing(harness: _Harness) -> None:
    harness.directory.gone.add(LEAVER)

    report = await harness.sweep(dry_run=False).run()

    assert await holdings(harness.vault_kv, LEAVER) == ALL_HELD
    assert harness.gone_since() == {LEAVER: NOW}
    assert (report.gone, report.due, report.removed) == (1, 0, 0)


async def test_a_departure_past_the_window_removes_everything_the_subject_holds(
    harness: _Harness,
) -> None:
    harness.directory.gone.add(LEAVER)
    harness.set_gone_since({LEAVER: NOW - 14 * DAY})

    with structlog.testing.capture_logs() as logs:
        report = await harness.sweep(dry_run=False).run()

    assert await holdings(harness.vault_kv, LEAVER) == NOTHING_HELD
    assert await holdings(harness.vault_kv, STAYER) == ALL_HELD
    # Unlink's upstream revocation, with the refresh token.
    assert harness.revocations.tokens == ["refresh-placeholder"]
    assert harness.gone_since() == {}
    assert report.removed == 1
    [removed] = [e for e in logs if e["event"] == "offboarding.removed"]
    assert removed["subject"] == LEAVER
    assert removed["dry_run"] is False
    assert removed["reason"] == "disabled"
    [audit] = [e for e in logs if e["event"] == "audit"]
    assert audit["subject"] == LEAVER
    assert audit["action"] == "offboarding.removed"
    assert "dry_run=false" in audit["args_summary"]
    assert "x509" in audit["args_summary"]
    assert "principal-cache" in removed["stores"]


async def test_a_dry_run_removes_nothing_and_audits_what_it_would_remove(
    harness: _Harness,
) -> None:
    harness.directory.gone.add(LEAVER)
    harness.set_gone_since({LEAVER: NOW - 30 * DAY})

    with structlog.testing.capture_logs() as logs:
        report = await harness.sweep(dry_run=True).run()

    assert await holdings(harness.vault_kv, LEAVER) == ALL_HELD
    assert harness.revocations.tokens == []
    # Kept, so every dry run keeps reporting the subject.
    assert harness.gone_since() == {LEAVER: NOW - 30 * DAY}
    assert (report.due, report.removed, report.dry_run) == (1, 0, True)
    [planned] = [e for e in logs if e["event"] == "offboarding.removal_planned"]
    assert planned["dry_run"] is True
    assert "principal-cache" in planned["stores"]
    [audit] = [e for e in logs if e["event"] == "audit"]
    assert audit["action"] == "offboarding.removal_planned"
    assert "dry_run=true" in audit["args_summary"]


async def test_a_directory_outage_removes_no_one(harness: _Harness) -> None:
    harness.directory.failing |= {LEAVER, STAYER}
    harness.set_gone_since({LEAVER: NOW - 100 * DAY})

    with structlog.testing.capture_logs() as logs:
        report = await harness.sweep(dry_run=False).run()

    assert await holdings(harness.vault_kv, LEAVER) == ALL_HELD
    assert await holdings(harness.vault_kv, STAYER) == ALL_HELD
    assert harness.gone_since() == {LEAVER: NOW - 100 * DAY}
    assert (report.unknown, report.removed) == (2, 0)
    unavailable = [e for e in logs if e["event"] == "offboarding.directory_unavailable"]
    assert {e["subject"] for e in unavailable} == {LEAVER, STAYER}
    assert all(e["log_level"] == "warning" for e in unavailable)


async def test_a_subject_who_came_back_is_kept_and_forgotten(
    harness: _Harness,
) -> None:
    harness.set_gone_since({LEAVER: NOW - 13 * DAY})

    await harness.sweep(dry_run=False).run()

    assert await holdings(harness.vault_kv, LEAVER) == ALL_HELD
    assert harness.gone_since() == {}


async def test_a_failed_removal_keeps_the_subject_for_the_next_run(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.directory.gone.add(LEAVER)
    harness.set_gone_since({LEAVER: NOW - 14 * DAY})

    async def _fail(subject: str) -> None:
        raise VaultError("permission denied")

    monkeypatch.setattr(harness.stores.x509[X509_ALIASES[0]], "delete", _fail)

    with structlog.testing.capture_logs() as logs:
        report = await harness.sweep(dry_run=False).run()

    assert harness.gone_since() == {LEAVER: NOW - 14 * DAY}
    assert (report.removed, report.failed) == (0, 1)
    [failed] = [e for e in logs if e["event"] == "offboarding.remove_failed"]
    assert failed["subject"] == LEAVER
    assert failed["log_level"] == "warning"
    assert not [e for e in logs if e["event"] == "audit"]


async def test_revoked_pats_alone_are_nothing_to_remove(harness: _Harness) -> None:
    """A removed subject's PAT tombstones stay in the registry; they do not make it a candidate again."""
    harness.directory.gone.add(LEAVER)
    harness.set_gone_since({LEAVER: NOW - 14 * DAY})
    await harness.sweep(dry_run=False).run()

    assert LEAVER not in await harness.stores.inventory()


async def test_a_principal_cache_record_alone_is_nothing_to_remove(
    harness: _Harness,
) -> None:
    """Every user the broker has seen has a principal-cache record; only one holding a credential, PAT or approval is a candidate."""
    harness.directory.gone.add(LEAVER)
    harness.set_gone_since({LEAVER: NOW - 14 * DAY})
    await harness.sweep(dry_run=False).run()
    await seed_principal_cache_record(harness.vault_kv, LEAVER)

    assert LEAVER not in await harness.stores.inventory()


async def test_a_concurrent_record_write_fails_the_run(harness: _Harness) -> None:
    harness.set_gone_since({})
    harness.fake.cas_conflicts = 1

    with pytest.raises(Exception, match="another sweep"):
        await harness.sweep(dry_run=True).run()
