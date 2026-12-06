"""The facility support contact (issue #556) in every user-facing "Contact ..." message.

``Settings.support_contact`` is the one phrase each message puts after
"Contact"; every message is checked here with the contact set and unset.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from conftest import make_claims
from pydantic import ValidationError
from signing_keys import private_pem, shared_rsa_key

from af_mcp_broker.config import Settings
from af_mcp_broker.credentials import (
    BrokerIssuedProvider,
    BrokerIssuedTokenOptions,
    BrokerTokenIssuer,
    CredentialCache,
    CredentialRegistry,
)
from af_mcp_broker.credentials.condor import CondorTokenProvider
from af_mcp_broker.credentials.errors import (
    CredentialForbiddenError,
    CredentialNotFoundError,
    PosixIdentityRequiredError,
)
from af_mcp_broker.credentials.oidc import OIDCProvider
from af_mcp_broker.identity import TokenAudienceError, get_principal
from af_mcp_broker.service_registry import ServiceRegistry, ServiceSpec, ToolRouting
from af_mcp_broker.service_status import service_status

if TYPE_CHECKING:
    from collections.abc import Callable

_ISSUER = "https://keycloak.test/realms/connect"
_FALLBACK = "your facility's administrators"


@pytest.mark.parametrize(
    ("name", "url", "phrase"),
    [
        pytest.param(
            "AF support",
            "https://support.example.org",
            "AF support (https://support.example.org)",
            id="name-and-url",
        ),
        pytest.param(
            "AF support",
            "mailto:support@example.org",
            "AF support (mailto:support@example.org)",
            id="name-and-mailto",
        ),
        pytest.param(
            "",
            "https://support.example.org",
            "https://support.example.org",
            id="url-only",
        ),
        pytest.param("AF support", "", "AF support", id="name-only"),
        pytest.param("", "", _FALLBACK, id="unset"),
    ],
)
def test_support_contact_phrase(name: str, url: str, phrase: str) -> None:
    settings = Settings(oidc_issuer=_ISSUER, support_name=name, support_url=url)

    assert settings.support_contact == phrase


def test_support_contact_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUPPORT_NAME", "AF support")
    monkeypatch.setenv("SUPPORT_URL", "mailto:support@example.org")

    settings = Settings(oidc_issuer=_ISSUER)

    assert settings.support_name == "AF support"
    assert settings.support_url == "mailto:support@example.org"


@pytest.mark.parametrize(
    "url",
    ["", "https://support.example.org/help", "mailto:support@example.org"],
)
def test_support_url_accepts_https_mailto_or_empty(url: str) -> None:
    assert Settings(oidc_issuer=_ISSUER, support_url=url).support_url == url


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "http://support.example.org",
        "support.example.org",
        "https://",
        "mailto:",
        "https://support.example.org/a b",
    ],
)
def test_support_url_rejects_anything_else(url: str) -> None:
    with pytest.raises(ValidationError) as exc:
        Settings(oidc_issuer=_ISSUER, support_url=url)

    assert exc.value.errors()[0]["msg"] == (
        "Value error, support_url (SUPPORT_URL) must be empty, an https:// "
        "URL or a mailto: address."
    )


# (settings overrides, the phrase every message names)
_CONTACTS = [
    pytest.param({}, _FALLBACK, id="unset"),
    pytest.param(
        {"support_name": "AF support", "support_url": "mailto:support@example.org"},
        "AF support (mailto:support@example.org)",
        id="set",
    ),
]


def _settings(**support: str) -> Settings:
    return Settings(oidc_issuer=_ISSUER, **support)


def _issuer() -> BrokerTokenIssuer:
    return BrokerTokenIssuer(
        private_key_pem=private_pem(shared_rsa_key()),
        issuer="https://broker.test",
        ttl_seconds=600,
    )


class _KeycloakStatusClient:
    """Answers Keycloak's brokered-token endpoint with a fixed status."""

    def __init__(self, status_code: int) -> None:
        self._status_code = status_code

    async def get(self, url: str, **kwargs: Any) -> httpx2.Response:
        return httpx2.Response(self._status_code, request=httpx2.Request("GET", url))


@pytest.mark.parametrize(("support", "contact"), _CONTACTS)
async def test_oidc_forbidden_names_the_contact(
    support: dict[str, str], contact: str, make_principal: Callable[..., Any]
) -> None:
    provider = OIDCProvider(
        settings=_settings(**support),
        cache=CredentialCache(),
        alias="atlas-oidc",
        http_client=_KeycloakStatusClient(403),
    )

    with pytest.raises(CredentialForbiddenError) as exc:
        await provider._fetch_brokered_token(make_principal())

    assert exc.value.detail == (
        "Your account isn't authorized to retrieve a stored ATLAS IAM token. "
        f"Contact {contact} to be granted access, then link (or re-link) your "
        "ATLAS account from the portal's Identities page."
    )


@pytest.mark.parametrize(("support", "contact"), _CONTACTS)
async def test_broker_issued_without_posix_names_the_contact(
    support: dict[str, str], contact: str, make_principal: Callable[..., Any]
) -> None:
    provider = BrokerIssuedProvider(
        issuer=_issuer(),
        cache=CredentialCache(),
        alias="af-native",
        targets=frozenset({"condor-token-service"}),
        token_options={
            "condor-token-service": BrokerIssuedTokenOptions(
                audience="condor-token-service", requires_posix=True
            )
        },
        support_contact=_settings(**support).support_contact,
    )

    with pytest.raises(CredentialNotFoundError) as exc:
        await provider.issue(
            make_principal(uid=None, gid=None, unixname=None), "condor-token-service"
        )

    assert exc.value.detail == (
        "Service 'condor-token-service' requires POSIX identity claims "
        "(uid/gid/unixname) in its AF Broker Identity Token, which your "
        f"account does not have. Contact {contact} to request a POSIX identity."
    )


@pytest.mark.parametrize(("support", "contact"), _CONTACTS)
async def test_condor_without_posix_names_the_contact(
    support: dict[str, str], contact: str, make_principal: Callable[..., Any]
) -> None:
    provider = CondorTokenProvider(
        issuer=_issuer(),
        cache=CredentialCache(),
        alias="condor",
        targets=frozenset({"condor-mcp"}),
        service_url="http://condor-token-service.test",
        http_client=httpx2.AsyncClient(),
        support_contact=_settings(**support).support_contact,
    )

    with pytest.raises(CredentialNotFoundError) as exc:
        await provider.issue(
            make_principal(uid=None, gid=None, unixname=None), "condor-mcp"
        )

    assert exc.value.detail == (
        "Service 'condor-mcp' requires a POSIX identity (uid/gid/unixname) — "
        "HTCondor IDTOKENs are minted for your unix account, which your "
        f"account does not have. Contact {contact} to request a POSIX identity."
    )


@pytest.mark.parametrize(("support", "contact"), _CONTACTS)
def test_x509_without_posix_names_the_contact(
    support: dict[str, str], contact: str
) -> None:
    settings = _settings(**support)

    error = PosixIdentityRequiredError("ami", settings=settings)

    assert str(error) == (
        "Service 'ami' requires an x509/VOMS proxy, which needs a POSIX (grid) "
        "identity your account does not have. The broker looked for the "
        f"Keycloak profile attributes {settings.posix_uid_attribute!r}/"
        f"{settings.posix_gid_attribute!r}/{settings.posix_unixname_attribute!r} "
        f"and found none of them set. Contact {contact} to request a grid "
        "identity."
    )


@pytest.mark.parametrize(("support", "contact"), _CONTACTS)
async def test_audience_mismatch_names_the_contact(
    support: dict[str, str],
    contact: str,
    settings: Settings,
    sig_key: Any,
    prime_jwks: Callable[..., None],
    static_principal_cache: Any,
) -> None:
    cache, _directory = static_principal_cache
    prime_jwks([sig_key.jwk])
    token = sig_key.sign(make_claims(aud="some-other-service"))

    with pytest.raises(TokenAudienceError) as exc:
        await get_principal(
            token,
            settings.model_copy(update=support),
            cache,
            httpx2.AsyncClient(),
        )

    request_id = exc.value.detail["request_id"]
    assert exc.value.detail["message"] == (
        "Your account is not authorized to use this platform yet. "
        f"Contact {contact} and quote this ID: {request_id}"
    )


def _spec(**overrides: Any) -> ServiceSpec:
    fields: dict[str, Any] = {
        "name": "example",
        "prefix": "example",
        "url": "http://example.invalid/mcp",
        "transport": "http",
        "required_permission": "__none__",
        "auth_type": "none",
    }
    fields.update(overrides)
    return ServiceSpec(**fields)


async def _status_detail(
    spec: ServiceSpec, registry: ServiceRegistry, contact: str, make_principal: Any
) -> tuple[str, str]:
    status, detail, _request_id, _link_state = await service_status(
        spec,
        make_principal(),
        set(),
        CredentialRegistry(),
        registry,
        support_contact=contact,
    )
    return status, detail


@pytest.mark.parametrize(("support", "contact"), _CONTACTS)
async def test_permission_required_status_names_the_contact(
    support: dict[str, str], contact: str, make_principal: Callable[..., Any]
) -> None:
    spec = _spec(required_permission="read_data")
    registry = ServiceRegistry()
    registry.register(spec)

    assert await _status_detail(
        spec, registry, _settings(**support).support_contact, make_principal
    ) == (
        "permission_required",
        "Your account doesn't have the access this service requires. "
        f"Contact {contact}. Call the gateway_service service's `af_whoami` method "
        "to see your current permissions.",
    )


@pytest.mark.parametrize(("support", "contact"), _CONTACTS)
async def test_misconfigured_status_names_the_contact(
    support: dict[str, str], contact: str, make_principal: Callable[..., Any]
) -> None:
    # A credential is expected but no provider resolves for the target.
    spec = _spec(auth_type="bearer")
    registry = ServiceRegistry()
    registry.register(spec)

    assert await _status_detail(
        spec, registry, _settings(**support).support_contact, make_principal
    ) == ("misconfigured", f"This service is misconfigured. Contact {contact}.")


@pytest.mark.parametrize(("support", "contact"), _CONTACTS)
async def test_no_routable_tools_status_names_the_contact(
    support: dict[str, str], contact: str, make_principal: Callable[..., Any]
) -> None:
    spec = _spec()
    registry = ServiceRegistry()
    registry.register(spec)
    registry.record_tool_routing(
        ToolRouting(service="example", advertised=3, unroutable=("a", "b", "c"))
    )

    assert await _status_detail(
        spec, registry, _settings(**support).support_contact, make_principal
    ) == (
        "misconfigured",
        "No routable tools: the service advertises tools the gateway cannot "
        f"route (3 advertised, 0 routable). Contact {contact}.",
    )
