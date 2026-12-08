"""Tests for ``credentials/redeem.py`` -- the backend-facing redeem flows and the per-target provider lookups.

A backend presents a broker identity token; the service maps its audience to
a target of the kind, serves the stored credential, renews it hands-free when
it is missing or close to expiry, and audits every release and every failed
renewal. The providers here are the real ones over in-memory fakes of their
Vault stores and token-service clients.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import pytest
import structlog
from krb5_token_support import FakeKrb5VaultStore, _FakeClient, _ticket
from pydantic import SecretStr
from servicex_support import FakeServiceXClient, FakeServiceXStore
from x509_fakes import PEM, FakeVomsClient, FakeX509Store

from af_mcp_broker.config import Settings
from af_mcp_broker.credentials import (
    CredentialCache,
    CredentialRegistry,
    KrbTokenProvider,
    ServiceXProvider,
    X509Provider,
)
from af_mcp_broker.credentials import redeem as redeem_module
from af_mcp_broker.credentials.errors import (
    CredentialTargetNotFoundError,
    Krb5TokenBadCredentialError,
    RedeemAudienceNotAllowedError,
    RedeemIdentityUnlinkedError,
    RedeemNothingToReleaseError,
    ServiceXBadRefreshTokenError,
    VomsServiceBadPassphraseError,
)
from af_mcp_broker.credentials.redeem import (
    REDEEM_MIN_REMAINING_SECONDS,
    CredentialRedeemService,
)

if TYPE_CHECKING:
    from af_mcp_broker.audit import AuditRecord

SUBJECT = "sub-abc"
X509_TARGET = "ami"
X509_AUDIENCE = "ami-mcp"
KRB5_TARGET = "krb5-backend"
KRB5_AUDIENCE = "krb5-backend-mcp"
SERVICEX_TARGET = "servicex"
SERVICEX_AUDIENCE = "servicex-mcp"
NEAR_EXPIRY = REDEEM_MIN_REMAINING_SECONDS - 300
FRESH = REDEEM_MIN_REMAINING_SECONDS + 3600


class _Kinds:
    """The three providers, their fakes, and the service over them."""

    def __init__(self) -> None:
        cache = CredentialCache()
        self.x509_store = FakeX509Store()
        self.voms_client = FakeVomsClient()
        self.x509 = X509Provider(
            Settings(),
            cache,
            self.voms_client,  # type: ignore[arg-type]
            self.x509_store,  # type: ignore[arg-type]
            targets=frozenset({X509_TARGET}),
        )
        self.krb5_store = FakeKrb5VaultStore()
        self.krb5_client = _FakeClient()
        self.krb5 = KrbTokenProvider(
            self.krb5_client,  # type: ignore[arg-type]
            cache,
            self.krb5_store,  # type: ignore[arg-type]
            alias="krb5",
            targets=frozenset({KRB5_TARGET}),
        )
        self.servicex_store = FakeServiceXStore()
        self.servicex_client = FakeServiceXClient()
        self.servicex = ServiceXProvider(
            servicex_client=self.servicex_client,  # type: ignore[arg-type]
            vault_store=self.servicex_store,  # type: ignore[arg-type]
            cache=cache,
            alias="servicex",
            targets=frozenset({SERVICEX_TARGET}),
        )
        registry = CredentialRegistry()
        registry.register(X509_TARGET, self.x509)
        registry.register(KRB5_TARGET, self.krb5)
        registry.register(SERVICEX_TARGET, self.servicex)
        self.service = CredentialRedeemService(
            registry,
            x509_targets=[X509_TARGET],
            krb5_targets=[KRB5_TARGET],
            servicex_targets=[SERVICEX_TARGET],
            x509_audiences={X509_AUDIENCE: X509_TARGET},
            krb5_audiences={KRB5_AUDIENCE: KRB5_TARGET},
            servicex_audiences={SERVICEX_AUDIENCE: SERVICEX_TARGET},
        )

    async def seed_x509(self, *, remaining: float | None, linked: bool = True) -> None:
        if linked:
            await self.x509_store.store_link(
                SUBJECT,
                passphrase=SecretStr("stored-passphrase"),
                unixname="tuser",
                uid=1000,
                gid=1000,
            )
        if remaining is not None:
            await self.x509_store.store_proxy(
                SUBJECT,
                pem=PEM,
                dn="/DC=ch/CN=Test User",
                voms_attributes=["/atlas"],
                not_after=time.time() + remaining,
                nickname="tuser",
            )

    async def seed_krb5(self, *, remaining: float | None, keytab: bool = False) -> None:
        if keytab:
            await self.krb5_store.store_link(
                SUBJECT, username="tuser", keytab_b64=SecretStr("a2V5dGFi")
            )
        if remaining is not None:
            await self.krb5_store.store_ticket(
                SUBJECT,
                ccache_b64=SecretStr("c3RvcmVk"),
                principal="tuser@CERN.CH",
                realm="CERN.CH",
                not_after=time.time() + remaining,
                renew_until=time.time() + 86400,
            )

    async def seed_servicex(
        self, *, remaining: float | None, linked: bool = True
    ) -> None:
        if linked:
            await self.servicex_store.store_link(
                SUBJECT, refresh_token=SecretStr("refresh")
            )
        if remaining is not None:
            await self.servicex_store.store_token(
                SUBJECT,
                access_token="stored-access-token",
                expires_at=time.time() + remaining,
            )


@pytest.fixture
def kinds() -> _Kinds:
    return _Kinds()


@pytest.fixture
def audits(monkeypatch: pytest.MonkeyPatch) -> list[AuditRecord]:
    """Every audit record the service writes, in order."""
    records: list[AuditRecord] = []

    async def _capture(record: AuditRecord) -> None:
        records.append(record)

    monkeypatch.setattr(redeem_module, "write_audit", _capture)
    return records


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The service's log lines, through a fresh module logger."""
    monkeypatch.setattr(
        redeem_module, "log", structlog.get_logger(redeem_module.__name__)
    )
    with structlog.testing.capture_logs() as captured:
        yield captured


def _released(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in logs if e["event"] == "credential_redeem.stored_released"]


class TestProviderLookup:
    async def test_resolves_each_kind_by_target(self, kinds: _Kinds) -> None:
        assert await kinds.service.x509_provider(X509_TARGET) is kinds.x509
        assert await kinds.service.krb5_provider(KRB5_TARGET) is kinds.krb5
        assert await kinds.service.servicex_provider(SERVICEX_TARGET) is kinds.servicex

    async def test_an_unregistered_target_is_not_found(self, kinds: _Kinds) -> None:
        with pytest.raises(CredentialTargetNotFoundError) as excinfo:
            await kinds.service.x509_provider("nope")
        assert (
            excinfo.value.detail
            == "No x509 credential provider is configured for 'nope'"
        )

    async def test_a_target_of_another_kind_is_not_found(self, kinds: _Kinds) -> None:
        with pytest.raises(CredentialTargetNotFoundError) as excinfo:
            await kinds.service.krb5_provider(X509_TARGET)
        assert excinfo.value.detail == "Target 'ami' is not a krb5-token target"

    def test_the_default_target_is_the_first_configured(self, kinds: _Kinds) -> None:
        assert kinds.service.resolve_x509_target(None) == X509_TARGET
        assert kinds.service.resolve_krb5_target("other") == "other"
        assert kinds.service.resolve_servicex_target(None) == SERVICEX_TARGET

    def test_no_configured_target_is_not_found(self) -> None:
        service = CredentialRedeemService(
            CredentialRegistry(),
            x509_targets=[],
            krb5_targets=[],
            servicex_targets=[],
            x509_audiences={},
            krb5_audiences={},
            servicex_audiences={},
        )
        with pytest.raises(CredentialTargetNotFoundError) as excinfo:
            service.resolve_servicex_target(None)
        assert excinfo.value.detail == "No servicex-token target is configured"


class TestX509Redeem:
    async def _redeem(self, kinds: _Kinds) -> Any:
        return await kinds.service.redeem_x509_proxy(
            subject=SUBJECT, token_aud=X509_AUDIENCE, uid=1000, jti="jti-1"
        )

    async def test_serves_the_stored_proxy(
        self, kinds: _Kinds, audits: list[AuditRecord]
    ) -> None:
        await kinds.seed_x509(remaining=FRESH)

        resp = await self._redeem(kinds)

        assert resp.pem == PEM
        assert resp.nickname == "tuser"
        assert kinds.voms_client.calls == []
        [audit] = audits
        assert audit.outcome == "success"
        assert audit.args_summary == "proxy released to backend 'ami'"
        assert audit.target == X509_TARGET
        assert audit.jti == "jti-1"

    async def test_renews_a_proxy_close_to_expiry(
        self, kinds: _Kinds, audits: list[AuditRecord]
    ) -> None:
        await kinds.seed_x509(remaining=NEAR_EXPIRY)

        resp = await self._redeem(kinds)

        assert len(kinds.voms_client.calls) == 1
        assert resp.remaining_seconds > REDEEM_MIN_REMAINING_SECONDS
        [audit] = audits
        assert (
            audit.args_summary
            == "proxy renewed hands-free and released to backend 'ami'"
        )

    async def test_a_rejected_passphrase_unlinks_and_refuses(
        self, kinds: _Kinds, audits: list[AuditRecord]
    ) -> None:
        kinds.voms_client.outcome = VomsServiceBadPassphraseError()
        await kinds.seed_x509(remaining=None)

        with pytest.raises(RedeemIdentityUnlinkedError) as excinfo:
            await self._redeem(kinds)

        assert "Re-link it at the AF portal" in excinfo.value.detail
        assert await kinds.x509_store.get_link(SUBJECT) is None
        [audit] = audits
        assert audit.outcome == "error"
        assert audit.args_summary == (
            "hands-free renewal failed: stored passphrase rejected; identity unlinked"
        )

    async def test_a_still_valid_proxy_is_released_when_the_renewal_unlinked(
        self, kinds: _Kinds, audits: list[AuditRecord], logs: list[dict[str, Any]]
    ) -> None:
        kinds.voms_client.outcome = VomsServiceBadPassphraseError()
        await kinds.seed_x509(remaining=NEAR_EXPIRY)

        resp = await self._redeem(kinds)

        assert resp.pem == PEM
        [released] = _released(logs)
        assert released["log_level"] == "warning"
        assert released["reason"] == "unlinked"
        assert [a.outcome for a in audits] == ["error", "success"]

    async def test_not_linked_is_the_mint_hint(
        self, kinds: _Kinds, audits: list[AuditRecord]
    ) -> None:
        with pytest.raises(RedeemNothingToReleaseError) as excinfo:
            await self._redeem(kinds)

        assert not isinstance(excinfo.value, RedeemIdentityUnlinkedError)
        assert "mint one at the AF portal" in excinfo.value.detail
        assert audits == []

    async def test_an_unmapped_audience_is_refused_and_audited(
        self, kinds: _Kinds, audits: list[AuditRecord]
    ) -> None:
        with pytest.raises(RedeemAudienceNotAllowedError) as excinfo:
            await kinds.service.redeem_x509_proxy(
                subject=SUBJECT, token_aud="other", uid=1000, jti="jti-1"
            )

        assert (
            excinfo.value.detail == "Audience 'other' is not a configured x509 target"
        )
        [audit] = audits
        assert audit.outcome == "denied"
        assert audit.target == "other"


class TestKrb5Redeem:
    async def _redeem(self, kinds: _Kinds) -> Any:
        return await kinds.service.redeem_krb5_ticket(
            subject=SUBJECT, token_aud=KRB5_AUDIENCE, uid=1000, jti="jti-2"
        )

    async def test_serves_the_stored_ticket(
        self, kinds: _Kinds, audits: list[AuditRecord]
    ) -> None:
        await kinds.seed_krb5(remaining=FRESH)

        resp = await self._redeem(kinds)

        assert resp.ccache_b64 == "c3RvcmVk"
        assert kinds.krb5_client.renew_calls == []
        [audit] = audits
        assert audit.action == "krb5_ticket_release"
        assert audit.args_summary == (
            "ticket for 'tuser@CERN.CH' released to backend 'krb5-backend'"
        )

    async def test_renews_a_ticket_close_to_expiry(
        self, kinds: _Kinds, audits: list[AuditRecord]
    ) -> None:
        kinds.krb5_client._renew_ticket = _ticket(
            not_after=time.time() + 3 * 3600, ccache_b64="cmVuZXdlZA=="
        )
        await kinds.seed_krb5(remaining=NEAR_EXPIRY)

        resp = await self._redeem(kinds)

        assert resp.ccache_b64 == "cmVuZXdlZA=="
        assert len(kinds.krb5_client.renew_calls) == 1
        [audit] = audits
        assert audit.args_summary == (
            "ticket for 'alice@CERN.CH' renewed hands-free (renew) and released "
            "to backend 'krb5-backend'"
        )

    async def test_a_rejected_keytab_unlinks_and_refuses(
        self, kinds: _Kinds, audits: list[AuditRecord]
    ) -> None:
        kinds.krb5_client._error = Krb5TokenBadCredentialError()
        await kinds.seed_krb5(remaining=None, keytab=True)

        with pytest.raises(RedeemIdentityUnlinkedError) as excinfo:
            await self._redeem(kinds)

        assert "/v1/krb5/ticket" in excinfo.value.detail
        assert await kinds.krb5_store.get_link(SUBJECT) is None
        [audit] = audits
        assert audit.action == "krb5_ticket_release"
        assert audit.outcome == "error"
        assert audit.args_summary == (
            "hands-free renewal failed: stored keytab rejected; identity unlinked"
        )

    async def test_not_linked_is_the_mint_hint(
        self, kinds: _Kinds, audits: list[AuditRecord]
    ) -> None:
        with pytest.raises(RedeemNothingToReleaseError) as excinfo:
            await self._redeem(kinds)

        assert not isinstance(excinfo.value, RedeemIdentityUnlinkedError)
        assert excinfo.value.detail == (
            "No Kerberos ticket is cached for this account — "
            "mint one via POST /v1/krb5/ticket and retry."
        )
        assert audits == []

    async def test_an_unmapped_audience_is_refused_and_audited(
        self, kinds: _Kinds, audits: list[AuditRecord]
    ) -> None:
        with pytest.raises(RedeemAudienceNotAllowedError):
            await kinds.service.redeem_krb5_ticket(
                subject=SUBJECT, token_aud=X509_AUDIENCE, uid=1000, jti="jti-2"
            )

        [audit] = audits
        assert audit.action == "krb5_ticket_release"
        assert audit.outcome == "denied"


class TestServiceXRedeem:
    async def _redeem(self, kinds: _Kinds) -> Any:
        return await kinds.service.redeem_servicex_token(
            subject=SUBJECT, token_aud=SERVICEX_AUDIENCE, uid=1000, jti="jti-3"
        )

    async def test_serves_the_stored_token(
        self, kinds: _Kinds, audits: list[AuditRecord]
    ) -> None:
        await kinds.seed_servicex(remaining=FRESH)

        resp = await self._redeem(kinds)

        assert resp.access_token == "stored-access-token"
        assert kinds.servicex_client.calls == []
        [audit] = audits
        assert audit.args_summary == "access token released to backend 'servicex'"

    async def test_redeems_a_token_close_to_expiry(
        self, kinds: _Kinds, audits: list[AuditRecord]
    ) -> None:
        await kinds.seed_servicex(remaining=NEAR_EXPIRY)

        resp = await self._redeem(kinds)

        assert resp.access_token == "fresh-access-token"
        assert len(kinds.servicex_client.calls) == 1
        [audit] = audits
        assert audit.args_summary == (
            "access token redeemed hands-free and released to backend 'servicex'"
        )

    async def test_a_rejected_refresh_token_unlinks_and_refuses(
        self, kinds: _Kinds, audits: list[AuditRecord]
    ) -> None:
        kinds.servicex_client.outcome = ServiceXBadRefreshTokenError()
        await kinds.seed_servicex(remaining=None)

        with pytest.raises(RedeemIdentityUnlinkedError) as excinfo:
            await self._redeem(kinds)

        assert "Re-link it via POST /v1/servicex/link" in excinfo.value.detail
        assert await kinds.servicex_store.get_link(SUBJECT) is None
        [audit] = audits
        assert audit.outcome == "error"

    async def test_not_linked_is_the_link_hint(
        self, kinds: _Kinds, audits: list[AuditRecord]
    ) -> None:
        await kinds.seed_servicex(remaining=None, linked=False)

        with pytest.raises(RedeemNothingToReleaseError) as excinfo:
            await self._redeem(kinds)

        assert not isinstance(excinfo.value, RedeemIdentityUnlinkedError)
        assert "link one via POST /v1/servicex/link" in excinfo.value.detail
        assert audits == []
