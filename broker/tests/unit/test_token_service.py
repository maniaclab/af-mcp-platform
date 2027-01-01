"""Tests for ``tokens/service.py`` -- the PAT rules shared by every caller of the token registry.

The service owns who may mint, list, revoke and delete which PAT: an owner
manages only their own tokens, the admin views (another subject's list,
revoking anyone's token, revoking all of a subject's tokens, the active
counts the user search shows) need the admin permission, and every state
change writes its audit record. The service checks the admin permission
itself, independently of any route dependency.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest

from af_mcp_broker.authorization import (
    PLATFORM_TOKENS_REVOKE,
    PLATFORM_USERS_READ,
    EntitlementPolicy,
)
from af_mcp_broker.client_authorizations import InMemoryClientAuthorizationBackend
from af_mcp_broker.pat import PAT_PREFIX
from af_mcp_broker.shared_state import InMemorySharedState
from af_mcp_broker.token_registry import (
    _MAX_MINTS_PER_HOUR,
    InMemoryTokenRegistryBackend,
    TokenRecord,
    TokenRegistry,
)
from af_mcp_broker.tokens import service as service_module
from af_mcp_broker.tokens.errors import (
    ClientAuthorizationNotFoundError,
    InvalidApprovalError,
    TokenGrantError,
    TokenMintRateLimitedError,
    TokenNameConflictError,
    TokenNotFoundError,
    TokenNotOwnedError,
    TokenPermissionRequiredError,
    TokenStillActiveError,
)
from af_mcp_broker.tokens.service import TokenService

if TYPE_CHECKING:
    from collections.abc import Callable

    from af_mcp_broker.audit import AuditRecord
    from af_mcp_broker.principal import Principal

ADMIN_GROUP = "token-admins"
USER_GROUP = "atlas"
DEFAULT_EXPIRY_DAYS = 90
CLIENT_ID = "https://client.example/oauth/client-metadata.json"


@pytest.fixture
def registry() -> TokenRegistry:
    return TokenRegistry(InMemoryTokenRegistryBackend(), InMemorySharedState())


@pytest.fixture
def service(registry: TokenRegistry) -> TokenService:
    policy = EntitlementPolicy(
        group_permissions={
            ADMIN_GROUP: [PLATFORM_USERS_READ, PLATFORM_TOKENS_REVOKE],
            USER_GROUP: ["read_data"],
        }
    )
    return TokenService(
        registry, policy, DEFAULT_EXPIRY_DAYS, InMemoryClientAuthorizationBackend()
    )


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch) -> list[AuditRecord]:
    records: list[AuditRecord] = []

    async def _capture(record: AuditRecord) -> None:
        records.append(record)

    monkeypatch.setattr(service_module, "write_audit", _capture)
    return records


@pytest.fixture
def user(make_principal: Callable[..., Principal]) -> Principal:
    return make_principal(subject="sub-owner", groups=[USER_GROUP])


@pytest.fixture
def other(make_principal: Callable[..., Principal]) -> Principal:
    return make_principal(subject="sub-other", groups=[USER_GROUP])


@pytest.fixture
def admin(make_principal: Callable[..., Principal]) -> Principal:
    return make_principal(subject="sub-admin", groups=[ADMIN_GROUP])


async def _mint(service: TokenService, principal: Principal, name: str) -> str:
    minted = await service.mint(
        principal,
        name=name,
        note=None,
        expires_in_days=None,
        never_expires=False,
        permissions=None,
    )
    return minted.lookup_id


async def _mint_for_client(
    service: TokenService,
    subject: str,
    client_name: str | None,
    *,
    client_id: str = CLIENT_ID,
    permissions: frozenset[str] = frozenset({"read_data"}),
    expires_in_days: int = 30,
    name: str | None = None,
    note: str | None = None,
) -> str:
    return await service.mint_for_client(
        subject,
        client_id=client_id,
        client_name=client_name,
        permissions=permissions,
        expires_in_days=expires_in_days,
        name=name,
        note=note,
    )


async def _seed_expired(
    registry: TokenRegistry, *, subject: str, lookup_id: str
) -> None:
    now = time.time()
    await registry.put(
        TokenRecord(
            lookup_id=lookup_id,
            principal_id=subject,
            secret_hash="unused",
            name=f"expired-{lookup_id}",
            created_at=now - 100,
            expires_at=now - 10,
            revoked_at=None,
            last_used_at=None,
        )
    )


class TestMint:
    async def test_mint_returns_the_plaintext_once_and_audits_it(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        minted = await service.mint(
            user,
            name=" laptop ",
            note=" my note ",
            expires_in_days=None,
            never_expires=False,
            permissions=None,
        )

        assert minted.token.startswith(PAT_PREFIX)
        assert minted.name == "laptop"
        assert minted.note == "my note"
        assert minted.expires_at is not None
        assert minted.permission_grant is None
        [record] = audited
        assert record.action == "token.minted"
        assert record.subject == user.subject
        assert record.token_id == minted.lookup_id
        assert record.args_summary == (
            f"lookup_id={minted.lookup_id} name='laptop' never_expires=False "
            f"expires_at={minted.expires_at} permissions=all via=api"
        )

    async def test_never_expires_mints_without_an_expiry(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        minted = await service.mint(
            user,
            name=None,
            note=None,
            expires_in_days=None,
            never_expires=True,
            permissions=None,
        )

        assert minted.expires_at is None
        assert audited[0].args_summary.endswith(
            "never_expires=True expires_at=none permissions=all via=api"
        )

    async def test_default_expiry_is_the_configured_days(
        self,
        service: TokenService,
        registry: TokenRegistry,
        user: Principal,
        audited: list[AuditRecord],
    ) -> None:
        before = time.time()
        minted = await service.mint(
            user,
            name=None,
            note=None,
            expires_in_days=None,
            never_expires=False,
            permissions=None,
        )
        [summary] = await service.list_own(user)

        assert summary.lookup_id == minted.lookup_id
        assert minted.expires_at is not None
        expected = before + DEFAULT_EXPIRY_DAYS * 86400
        [record] = await registry.list_for_principal(user.subject)
        assert record.expires_at == pytest.approx(expected, abs=5)

    async def test_a_grant_beyond_the_callers_permissions_is_refused(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        with pytest.raises(TokenGrantError) as excinfo:
            await service.mint(
                user,
                name=None,
                note=None,
                expires_in_days=None,
                never_expires=False,
                permissions=["read_data", "submit_jobs", "admin"],
            )

        assert excinfo.value.detail == (
            "Cannot grant permissions you don't currently hold: admin, submit_jobs"
        )
        assert audited == []
        assert await service.list_own(user) == []

    async def test_a_grant_within_the_callers_permissions_is_stored_sorted(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        minted = await service.mint(
            user,
            name=None,
            note=None,
            expires_in_days=None,
            never_expires=False,
            permissions=["read_data"],
        )

        assert minted.permission_grant == ["read_data"]

    async def test_the_audit_record_lists_the_grant_sorted(
        self, service: TokenService, admin: Principal, audited: list[AuditRecord]
    ) -> None:
        minted = await service.mint(
            admin,
            name="scoped",
            note=None,
            expires_in_days=None,
            never_expires=False,
            permissions=[PLATFORM_USERS_READ, PLATFORM_TOKENS_REVOKE],
        )

        [record] = audited
        assert record.args_summary == (
            f"lookup_id={minted.lookup_id} name='scoped' never_expires=False "
            f"expires_at={minted.expires_at} "
            f"permissions={PLATFORM_TOKENS_REVOKE},{PLATFORM_USERS_READ} via=api"
        )
        # The calling PAT's restriction, not the minted one's: a mint has none.
        assert record.permission_grant is None

    async def test_the_audit_record_tells_an_empty_grant_from_an_unrestricted_one(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        await service.mint(
            user,
            name=None,
            note=None,
            expires_in_days=None,
            never_expires=False,
            permissions=[],
        )

        assert " permissions=none via=api" in audited[0].args_summary

    async def test_a_duplicate_live_name_is_a_conflict(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        await _mint(service, user, "dup")

        with pytest.raises(TokenNameConflictError) as excinfo:
            await _mint(service, user, "DUP")

        assert excinfo.value.detail == "Token name 'DUP' is already in use."

    async def test_minting_past_the_hourly_cap_is_rate_limited(
        self,
        service: TokenService,
        registry: TokenRegistry,
        user: Principal,
        audited: list[AuditRecord],
    ) -> None:
        for _ in range(_MAX_MINTS_PER_HOUR):
            await registry.record_mint(user.subject)

        with pytest.raises(TokenMintRateLimitedError) as excinfo:
            await _mint(service, user, "one-too-many")

        assert excinfo.value.detail.startswith("Too many tokens minted")
        assert excinfo.value.retry_after_seconds > 0


class TestClientMint:
    """The OAuth bootstrap mint keeps its own naming rules (a client-named token that falls back to the dated default) and shares ``mint``'s rate limit and audit record."""

    async def test_mints_a_token_named_after_the_client(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        plaintext = await _mint_for_client(service, user.subject, "Claude Code")

        assert plaintext.startswith(PAT_PREFIX)
        [summary] = await service.list_own(user)
        assert summary.name == "Claude Code"
        assert summary.note == (
            "Created automatically when you connected an MCP client."
        )
        assert summary.expires_at is not None

    async def test_audits_the_mint_as_from_the_oauth_bootstrap(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        plaintext = await _mint_for_client(service, user.subject, "Claude Code")

        [summary] = await service.list_own(user)
        [record] = audited
        assert record.action == "token.minted"
        assert record.action_type == "state_change"
        assert record.subject == user.subject
        # The bootstrap knows only the login's subject, not a POSIX identity.
        assert record.uid is None
        assert record.token_id == summary.lookup_id
        assert record.args_summary == (
            f"lookup_id={summary.lookup_id} name='Claude Code' "
            f"never_expires=False expires_at={summary.expires_at} "
            f"permissions=read_data via=oauth_bootstrap client_id={CLIENT_ID}"
        )
        assert plaintext not in record.args_summary

    async def test_mints_a_permission_pat_with_the_approved_grant_and_expiry(
        self,
        service: TokenService,
        registry: TokenRegistry,
        user: Principal,
        audited: list[AuditRecord],
    ) -> None:
        before = time.time()

        await _mint_for_client(
            service,
            user.subject,
            "Claude Code",
            permissions=frozenset({"read_data", "submit_jobs"}),
            expires_in_days=7,
        )

        [record] = await registry.list_for_principal(user.subject)
        assert record.permission_grant == frozenset({"read_data", "submit_jobs"})
        assert record.client_id == CLIENT_ID
        assert record.expires_at == pytest.approx(before + 7 * 86400, abs=5)
        [summary] = await service.list_own(user)
        assert summary.client_id == CLIENT_ID
        assert summary.permission_grant == ["read_data", "submit_jobs"]

    async def test_a_clashing_client_name_falls_back_to_the_dated_default(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        await _mint_for_client(service, user.subject, "Claude Code")
        await _mint_for_client(service, user.subject, "Claude Code")

        names = [s.name for s in await service.list_own(user)]
        assert len(names) == 2
        assert names.count("Claude Code") == 1
        # The audit record names the token as stored, after the fallback.
        [fallback_name] = [n for n in names if n != "Claude Code"]
        assert f"name={fallback_name!r}" in audited[-1].args_summary

    async def test_mints_with_the_name_and_note_chosen_at_consent(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        await _mint_for_client(
            service,
            user.subject,
            "Claude Code",
            name="  laptop session  ",
            note=" analysis in ~/work/zee ",
        )

        [summary] = await service.list_own(user)
        assert summary.name == "laptop session"
        assert summary.note == "analysis in ~/work/zee"
        assert "name='laptop session'" in audited[-1].args_summary

    async def test_a_blank_name_and_note_keep_the_bootstrap_defaults(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        await _mint_for_client(
            service, user.subject, "Claude Code", name="   ", note=""
        )

        [summary] = await service.list_own(user)
        assert summary.name == "Claude Code"
        assert summary.note == (
            "Created automatically when you connected an MCP client."
        )

    async def test_a_chosen_name_taken_since_consent_falls_back_to_the_dated_default(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        await _mint(service, user, "Laptop Session")

        await _mint_for_client(
            service, user.subject, "Claude Code", name="laptop session"
        )

        names = sorted(s.name for s in await service.list_own(user))
        assert names[0] == "Laptop Session"
        assert names[1].startswith("mcp-")

    async def test_is_refused_at_the_mint_rate_limit_and_stores_nothing(
        self,
        service: TokenService,
        registry: TokenRegistry,
        user: Principal,
        audited: list[AuditRecord],
    ) -> None:
        for _ in range(_MAX_MINTS_PER_HOUR):
            await registry.record_mint(user.subject)

        with pytest.raises(TokenMintRateLimitedError) as excinfo:
            await _mint_for_client(service, user.subject, None)

        assert excinfo.value.detail.startswith("Too many tokens minted")
        assert excinfo.value.retry_after_seconds > 0
        assert await service.list_own(user) == []
        assert audited == []

    async def test_bootstrap_mints_use_up_the_api_mint_budget(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        for _ in range(_MAX_MINTS_PER_HOUR):
            await _mint_for_client(service, user.subject, None)

        with pytest.raises(TokenMintRateLimitedError):
            await _mint(service, user, "one-too-many")

    async def test_api_mints_use_up_the_bootstrap_mint_budget(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        for i in range(_MAX_MINTS_PER_HOUR):
            await _mint(service, user, f"t{i}")

        with pytest.raises(TokenMintRateLimitedError):
            await _mint_for_client(service, user.subject, None)


class TestClientTokenName:
    """The consent screen's token name: the default it pre-fills, and the check of a name the user chose, which follows ``mint``'s duplicate-name rule."""

    async def test_the_default_is_the_client_name_when_it_is_free(
        self, service: TokenService, user: Principal
    ) -> None:
        assert await service.consent_token_name(user, "Claude Code") == "Claude Code"

    async def test_there_is_no_default_when_a_live_token_holds_the_client_name(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        await _mint(service, user, "claude code")

        assert await service.consent_token_name(user, "Claude Code") is None

    async def test_there_is_no_default_for_a_client_without_a_name(
        self, service: TokenService, user: Principal
    ) -> None:
        assert await service.consent_token_name(user, None) is None

    async def test_a_free_name_is_returned_stripped(
        self, service: TokenService, user: Principal
    ) -> None:
        assert (
            await service.check_client_token_name(user, "  laptop session ")
            == "laptop session"
        )

    @pytest.mark.parametrize("name", [None, "", "   "])
    async def test_a_blank_name_is_none(
        self, service: TokenService, user: Principal, name: str | None
    ) -> None:
        assert await service.check_client_token_name(user, name) is None

    async def test_a_name_a_live_token_holds_is_a_conflict_ignoring_case(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        await _mint(service, user, "Laptop Session")

        with pytest.raises(TokenNameConflictError) as excinfo:
            await service.check_client_token_name(user, "laptop session")

        assert excinfo.value.detail == "Token name 'laptop session' is already in use."

    async def test_a_revoked_tokens_name_is_free(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        lookup_id = await _mint(service, user, "laptop session")
        await service.revoke_own(user, lookup_id)

        assert (
            await service.check_client_token_name(user, "laptop session")
            == "laptop session"
        )

    async def test_another_users_token_name_is_free(
        self,
        service: TokenService,
        user: Principal,
        other: Principal,
        audited: list[AuditRecord],
    ) -> None:
        await _mint(service, other, "laptop session")

        assert (
            await service.check_client_token_name(user, "laptop session")
            == "laptop session"
        )


class TestOwnerRevokeAndDelete:
    async def test_an_owner_revokes_their_own_token(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        lookup_id = await _mint(service, user, "t")
        audited.clear()

        revoked = await service.revoke_own(user, lookup_id)

        assert revoked.lookup_id == lookup_id
        assert revoked.revoked is True
        [summary] = await service.list_own(user)
        assert summary.revoked_at is not None
        [record] = audited
        assert record.action == "token.revoked"
        assert record.args_summary == f"lookup_id={lookup_id}"

    async def test_revoking_an_unknown_token_is_not_found(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        with pytest.raises(TokenNotFoundError) as excinfo:
            await service.revoke_own(user, "missing")

        assert excinfo.value.detail == "Unknown token"
        assert audited == []

    async def test_revoking_another_users_token_is_refused(
        self,
        service: TokenService,
        user: Principal,
        other: Principal,
        audited: list[AuditRecord],
    ) -> None:
        lookup_id = await _mint(service, user, "t")
        audited.clear()

        with pytest.raises(TokenNotOwnedError) as excinfo:
            await service.revoke_own(other, lookup_id)

        assert excinfo.value.detail == "Not your token"
        assert audited == []
        [summary] = await service.list_own(user)
        assert summary.revoked_at is None

    async def test_deleting_an_active_token_is_refused(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        lookup_id = await _mint(service, user, "t")

        with pytest.raises(TokenStillActiveError) as excinfo:
            await service.delete_own_record(user, lookup_id)

        assert excinfo.value.detail == (
            "Token is still active; revoke it before deleting it"
        )

    async def test_deleting_another_users_token_is_refused(
        self,
        service: TokenService,
        user: Principal,
        other: Principal,
        audited: list[AuditRecord],
    ) -> None:
        lookup_id = await _mint(service, user, "t")
        await service.revoke_own(user, lookup_id)

        with pytest.raises(TokenNotOwnedError):
            await service.delete_own_record(other, lookup_id)

    async def test_deleting_an_unknown_token_is_not_found(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        with pytest.raises(TokenNotFoundError):
            await service.delete_own_record(user, "missing")

    async def test_an_owner_deletes_their_revoked_token(
        self, service: TokenService, user: Principal, audited: list[AuditRecord]
    ) -> None:
        lookup_id = await _mint(service, user, "t")
        await service.revoke_own(user, lookup_id)
        audited.clear()

        deleted = await service.delete_own_record(user, lookup_id)

        assert deleted.lookup_id == lookup_id
        assert deleted.deleted is True
        assert await service.list_own(user) == []
        [record] = audited
        assert record.action == "token.deleted"
        assert record.token_id == lookup_id

    async def test_clearing_deletes_only_the_callers_inactive_tokens(
        self,
        service: TokenService,
        registry: TokenRegistry,
        user: Principal,
        other: Principal,
        audited: list[AuditRecord],
    ) -> None:
        active = await _mint(service, user, "active")
        revoked = await _mint(service, user, "revoked")
        await service.revoke_own(user, revoked)
        others = await _mint(service, other, "others")
        await service.revoke_own(other, others)
        await _seed_expired(registry, subject=user.subject, lookup_id="old")
        audited.clear()

        cleared = await service.clear_own_inactive(user)

        assert cleared.deleted == 2
        assert [s.lookup_id for s in await service.list_own(user)] == [active]
        assert [s.lookup_id for s in await service.list_own(other)] == [others]
        assert sorted(r.token_id for r in audited) == sorted([revoked, "old"])
        assert {r.action for r in audited} == {"token.deleted"}


class TestAdminViews:
    async def test_an_admin_lists_another_subjects_tokens(
        self,
        service: TokenService,
        user: Principal,
        admin: Principal,
        audited: list[AuditRecord],
    ) -> None:
        lookup_id = await _mint(service, user, "t")

        listed = await service.list_tokens_of(admin, user.subject)

        assert [s.lookup_id for s in listed] == [lookup_id]

    async def test_listing_another_subjects_tokens_needs_admin(
        self, service: TokenService, user: Principal, other: Principal
    ) -> None:
        with pytest.raises(TokenPermissionRequiredError) as excinfo:
            await service.list_tokens_of(other, user.subject)

        assert excinfo.value.permission == PLATFORM_USERS_READ

    async def test_an_admin_revokes_anyones_token_and_names_the_owner(
        self,
        service: TokenService,
        user: Principal,
        admin: Principal,
        audited: list[AuditRecord],
    ) -> None:
        lookup_id = await _mint(service, user, "t")
        audited.clear()

        revoked = await service.revoke_token_of_anyone(admin, lookup_id)

        assert revoked.revoked is True
        [summary] = await service.list_own(user)
        assert summary.revoked_at is not None
        [record] = audited
        assert record.action == "token.revoked"
        assert record.subject == admin.subject
        assert record.args_summary == (
            f"lookup_id={lookup_id} subject={user.subject} by_admin=true"
        )

    async def test_an_admin_revoking_an_unknown_token_is_not_found(
        self, service: TokenService, admin: Principal, audited: list[AuditRecord]
    ) -> None:
        with pytest.raises(TokenNotFoundError):
            await service.revoke_token_of_anyone(admin, "missing")

    async def test_revoking_anyones_token_needs_admin(
        self,
        service: TokenService,
        user: Principal,
        other: Principal,
        audited: list[AuditRecord],
    ) -> None:
        lookup_id = await _mint(service, user, "t")
        audited.clear()

        with pytest.raises(TokenPermissionRequiredError):
            await service.revoke_token_of_anyone(other, lookup_id)

        assert audited == []
        [summary] = await service.list_own(user)
        assert summary.revoked_at is None

    async def test_an_admin_revokes_every_active_token_of_a_subject(
        self,
        service: TokenService,
        user: Principal,
        admin: Principal,
        audited: list[AuditRecord],
    ) -> None:
        first = await _mint(service, user, "a")
        second = await _mint(service, user, "b")
        await service.revoke_own(user, second)
        audited.clear()

        revoked = await service.revoke_all_tokens_of(admin, user.subject)

        assert revoked.subject == user.subject
        assert revoked.revoked == [first]
        assert [r.token_id for r in audited] == [first]

    async def test_revoking_all_of_a_subjects_tokens_needs_admin(
        self, service: TokenService, user: Principal, other: Principal
    ) -> None:
        with pytest.raises(TokenPermissionRequiredError):
            await service.revoke_all_tokens_of(other, user.subject)

    async def test_active_token_counts_skip_revoked_and_expired_tokens(
        self,
        service: TokenService,
        registry: TokenRegistry,
        user: Principal,
        other: Principal,
        admin: Principal,
        audited: list[AuditRecord],
    ) -> None:
        await _mint(service, user, "a")
        revoked = await _mint(service, user, "b")
        await service.revoke_own(user, revoked)
        await _seed_expired(registry, subject=user.subject, lookup_id="old")

        counts = await service.active_token_counts(admin, [user.subject, other.subject])

        assert counts == [1, 0]

    async def test_active_token_counts_need_admin(
        self, service: TokenService, user: Principal
    ) -> None:
        with pytest.raises(TokenPermissionRequiredError):
            await service.active_token_counts(user, [user.subject])


class TestClientAuthorizations:
    """The approvals the MCP OAuth consent step stores, and revoking an app with every PAT it was minted."""

    async def test_an_approval_within_the_callers_permissions_validates(
        self, service: TokenService, user: Principal
    ) -> None:
        grant = service.validate_approval(user, ["read_data"], DEFAULT_EXPIRY_DAYS)

        assert grant == frozenset({"read_data"})

    async def test_an_approval_beyond_the_callers_permissions_is_refused(
        self, service: TokenService, user: Principal
    ) -> None:
        with pytest.raises(TokenGrantError) as excinfo:
            service.validate_approval(user, ["read_data", "admin"], 30)

        assert excinfo.value.detail == (
            "Cannot grant permissions you don't currently hold: admin"
        )

    async def test_an_approval_with_no_permission_is_refused(
        self, service: TokenService, user: Principal
    ) -> None:
        with pytest.raises(InvalidApprovalError) as excinfo:
            service.validate_approval(user, [], 30)

        assert excinfo.value.detail == "Choose at least one permission to approve."

    @pytest.mark.parametrize("days", [0, DEFAULT_EXPIRY_DAYS + 1])
    async def test_an_approval_outside_the_expiry_range_is_refused(
        self, service: TokenService, user: Principal, days: int
    ) -> None:
        with pytest.raises(InvalidApprovalError) as excinfo:
            service.validate_approval(user, ["read_data"], days)

        assert excinfo.value.detail == (
            f"expires_in_days must be between 1 and {DEFAULT_EXPIRY_DAYS}."
        )

    async def test_approving_stores_the_choice_and_a_repeat_overwrites_it(
        self, service: TokenService, user: Principal
    ) -> None:
        await service.approve_client(
            user,
            client_id=CLIENT_ID,
            client_name="Claude Code",
            permissions=frozenset({"read_data"}),
            expires_in_days=30,
        )
        await service.approve_client(
            user,
            client_id=CLIENT_ID,
            client_name="Claude Code",
            permissions=frozenset({"read_data"}),
            expires_in_days=7,
        )

        previous = await service.previous_approval(user, CLIENT_ID)
        assert previous is not None
        assert previous.permissions == ["read_data"]
        assert previous.expires_in_days == 7
        [listed] = (await service.list_client_authorizations(user)).authorizations
        assert listed.client_id == CLIENT_ID
        assert listed.client_id_host == "client.example"
        assert listed.client_name == "Claude Code"
        assert listed.live_token_count == 0

    async def test_no_previous_approval_is_none(
        self, service: TokenService, user: Principal
    ) -> None:
        assert await service.previous_approval(user, CLIENT_ID) is None

    async def test_the_listing_counts_only_the_clients_live_tokens(
        self,
        service: TokenService,
        user: Principal,
        audited: list[AuditRecord],
    ) -> None:
        await service.approve_client(
            user,
            client_id=CLIENT_ID,
            client_name=None,
            permissions=frozenset({"read_data"}),
            expires_in_days=30,
        )
        await _mint_for_client(service, user.subject, "a")
        revoked = await _mint_for_client(service, user.subject, "b")
        [revoked_row] = [s for s in await service.list_own(user) if s.name == "b"]
        await service.revoke_own(user, revoked_row.lookup_id)
        await _mint_for_client(
            service, user.subject, "other", client_id="https://other.example/c"
        )
        await _mint(service, user, "portal")

        [listed] = (await service.list_client_authorizations(user)).authorizations

        assert revoked.startswith(PAT_PREFIX)
        assert listed.live_token_count == 1

    async def test_revoking_an_app_revokes_its_tokens_and_forgets_it(
        self,
        service: TokenService,
        user: Principal,
        other: Principal,
        audited: list[AuditRecord],
    ) -> None:
        await service.approve_client(
            user,
            client_id=CLIENT_ID,
            client_name=None,
            permissions=frozenset({"read_data"}),
            expires_in_days=30,
        )
        await _mint_for_client(service, user.subject, "a")
        await _mint_for_client(service, user.subject, "b")
        await _mint_for_client(service, other.subject, "theirs")
        portal = await _mint(service, user, "portal")
        audited.clear()

        revoked = await service.revoke_client_authorization(user, CLIENT_ID)

        assert revoked.client_id == CLIENT_ID
        assert revoked.revoked_token_count == 2
        assert await service.previous_approval(user, CLIENT_ID) is None
        active = [s for s in await service.list_own(user) if s.revoked_at is None]
        assert [s.lookup_id for s in active] == [portal]
        [theirs] = await service.list_own(other)
        assert theirs.revoked_at is None
        assert [r.action for r in audited] == ["token.revoked", "token.revoked"]

    async def test_revoking_an_app_never_approved_is_not_found(
        self, service: TokenService, user: Principal
    ) -> None:
        with pytest.raises(ClientAuthorizationNotFoundError):
            await service.revoke_client_authorization(user, CLIENT_ID)

    async def test_an_admin_lists_and_revokes_another_subjects_app(
        self,
        service: TokenService,
        user: Principal,
        admin: Principal,
        audited: list[AuditRecord],
    ) -> None:
        await service.approve_client(
            user,
            client_id=CLIENT_ID,
            client_name=None,
            permissions=frozenset({"read_data"}),
            expires_in_days=30,
        )
        await _mint_for_client(service, user.subject, "a")
        audited.clear()

        listed = await service.list_client_authorizations_of(admin, user.subject)
        revoked = await service.revoke_client_authorization_of(
            admin, user.subject, CLIENT_ID
        )

        assert [a.client_id for a in listed.authorizations] == [CLIENT_ID]
        assert revoked.revoked_token_count == 1
        [record] = audited
        assert record.subject == admin.subject
        assert record.args_summary.endswith(f"subject={user.subject} by_admin=true")

    async def test_the_admin_views_need_their_permissions(
        self, service: TokenService, user: Principal, other: Principal
    ) -> None:
        with pytest.raises(TokenPermissionRequiredError) as listing:
            await service.list_client_authorizations_of(other, user.subject)
        with pytest.raises(TokenPermissionRequiredError) as revoking:
            await service.revoke_client_authorization_of(other, user.subject, CLIENT_ID)

        assert listing.value.permission == PLATFORM_USERS_READ
        assert revoking.value.permission == PLATFORM_TOKENS_REVOKE
