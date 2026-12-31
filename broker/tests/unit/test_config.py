from __future__ import annotations

import json

import pytest
import structlog.testing
from pydantic import BaseModel, ValidationError

from af_mcp_broker.config import (
    BrokerIssuedProviderConfig,
    CondorTokenProviderConfig,
    KeycloakBrokeredProviderConfig,
    KrbTokenProviderConfig,
    OAuth21DirectProviderConfig,
    ServiceXTokenProviderConfig,
    Settings,
    X509ProviderConfig,
    get_settings,
)
from af_mcp_broker.constants import BUILTIN_SERVICE_NAME


def test_get_settings_is_cached():
    assert get_settings() is get_settings()


def test_oidc_issuer_env_var_still_works(monkeypatch):
    """Bug 6 — dropping the explicit Field aliases must not break env names."""
    get_settings.cache_clear()
    monkeypatch.setenv("OIDC_ISSUER", "https://kc.example/realms/foo")
    monkeypatch.setenv("OIDC_AUDIENCE", "custom-aud")

    settings = get_settings()
    assert settings.oidc_issuer == "https://kc.example/realms/foo"
    assert settings.oidc_audience == "custom-aud"
    # jwks_uri is derived from the issuer when not set explicitly.
    assert settings.oidc_jwks_uri.startswith("https://kc.example/realms/foo/")
    get_settings.cache_clear()


def test_env_var_is_case_insensitive(monkeypatch):
    """pydantic-settings matches field names case-insensitively by default."""
    monkeypatch.setenv("oidc_audience", "lowercase-aud")
    assert Settings().oidc_audience == "lowercase-aud"


def test_oidc_backchannel_url_falls_back_to_issuer():
    """Without oidc_internal_url, back-channel calls go to the issuer."""
    settings = Settings(oidc_issuer="https://kc.example/realms/foo")
    assert settings.oidc_backchannel_url == "https://kc.example/realms/foo"


def test_oidc_backchannel_url_prefers_internal_url(monkeypatch):
    """OIDC_INTERNAL_URL redirects every server-to-server Keycloak call.

    Lets a deployment validate `iss` against the externally-advertised
    issuer while reaching Keycloak (JWKS, token endpoint, Admin REST API,
    brokered-token fetch) via an internal URL (e.g. same-cluster Keycloak
    reached over cluster-local DNS instead of hairpinning back through the
    public ingress).
    """
    get_settings.cache_clear()
    monkeypatch.setenv("OIDC_ISSUER", "https://kc.example/realms/foo")
    monkeypatch.setenv(
        "OIDC_INTERNAL_URL",
        "http://keycloak.internal.svc.cluster.local:8080/realms/foo",
    )

    settings = get_settings()
    assert (
        settings.oidc_backchannel_url
        == "http://keycloak.internal.svc.cluster.local:8080/realms/foo"
    )
    # iss validation must keep using the external issuer.
    assert settings.oidc_issuer == "https://kc.example/realms/foo"
    get_settings.cache_clear()


def test_oidc_jwks_uri_derived_from_internal_url():
    """JWKS derivation follows the back-channel URL, not the issuer."""
    settings = Settings(
        oidc_issuer="https://kc.example/realms/foo",
        oidc_internal_url="http://keycloak.internal.svc.cluster.local:8080/realms/foo",
    )
    assert settings.oidc_jwks_uri == (
        "http://keycloak.internal.svc.cluster.local:8080/realms/foo"
        "/protocol/openid-connect/certs"
    )


# ---------------------------------------------------------------------------
# identity_providers (issue #66 PR4) — discriminated-union parsing +
# oauth21-direct dependent-settings validation
# ---------------------------------------------------------------------------

_KEYCLOAK_ENTRY = {
    "type": "keycloak-brokered",
    "alias": "atlas-oidc",
    "targets": ["rucio"],
}

_OAUTH21_ENTRY = {
    "type": "oauth21-direct",
    "alias": "a",
    "targets": ["a"],
    "authorization_endpoint": "https://backend-as.example/authorize",
    "token_endpoint": "https://backend-as.example/token",
    "issuer": "https://backend-as.example",
}

_PUBLIC_ORIGIN = "https://mcp-portal.example"


def test_identity_providers_empty_list_is_valid():
    assert Settings().identity_providers == []


def test_identity_providers_keycloak_brokered_only_is_valid():
    settings = Settings(identity_providers=[_KEYCLOAK_ENTRY])

    assert [p.alias for p in settings.identity_providers] == ["atlas-oidc"]
    # broker_state_key/oauth21_client_id needed for this provider type


def test_identity_providers_discriminates_entries_by_type():
    settings = Settings(
        broker_state_key="fake-key",
        oauth21_client_id="https://mcp.example/.well-known/cimd",
        broker_public_origin=_PUBLIC_ORIGIN,
        identity_providers=[_KEYCLOAK_ENTRY, _OAUTH21_ENTRY],
    )
    assert [p.type for p in settings.identity_providers] == [
        "keycloak-brokered",
        "oauth21-direct",
    ]
    assert [p.alias for p in settings.identity_providers] == ["atlas-oidc", "a"]


def test_identity_providers_oauth21_direct_ok_when_state_key_and_client_id_set():
    settings = Settings(
        broker_state_key="fake-key",
        oauth21_client_id="https://mcp.example/.well-known/cimd",
        broker_public_origin=_PUBLIC_ORIGIN,
        identity_providers=[_OAUTH21_ENTRY],
    )

    assert [p.alias for p in settings.identity_providers] == ["a"]


@pytest.mark.parametrize(
    "alias",
    [
        "condor",
        "x509",
        "krb5",
        "servicex",
        "filesystem-mcp",
        "jupyterhub",
        "cern-gitlab",
        "indico-cern",
        "atlas-oidc",
        "rucio-mcp-escape",
        "cern_gitlab",
        "rucio_mcp_escape",
    ],
)
def test_identity_provider_alias_accepts_lowercase_words_joined_by_one_separator(
    alias,
):
    settings = Settings(identity_providers=[{**_KEYCLOAK_ENTRY, "alias": alias}])

    assert [p.alias for p in settings.identity_providers] == [alias]


@pytest.mark.parametrize(
    "model",
    [
        KeycloakBrokeredProviderConfig,
        OAuth21DirectProviderConfig,
        BrokerIssuedProviderConfig,
        CondorTokenProviderConfig,
        KrbTokenProviderConfig,
        X509ProviderConfig,
        ServiceXTokenProviderConfig,
    ],
)
@pytest.mark.parametrize(
    "alias",
    [
        "",
        "-leading",
        "trailing-",
        "double--dash",
        "_leading",
        "trailing_",
        "double__underscore",
        "a-b_c",
        "a_b-c",
        "Upper",
        "dotted.alias",
        "a/b",
        "..",
    ],
)
def test_identity_provider_alias_outside_the_pattern_is_refused(
    model: type[BaseModel], alias: str
):
    # The alias becomes a Vault KV path segment and part of the
    # OAUTH21_CLIENT_SECRET_<ALIAS> env var name, so every provider type
    # refuses it at settings load rather than at first use.
    with pytest.raises(ValidationError) as excinfo:
        model(alias=alias)

    assert any(
        error["loc"] == ("alias",) and error["type"] == "string_pattern_mismatch"
        for error in excinfo.value.errors()
    )


def test_identity_provider_aliases_must_be_unique_across_types():
    with pytest.raises(ValueError, match="'atlas-oidc'"):
        Settings(
            broker_state_key="fake-key",
            oauth21_client_id="https://mcp.example/.well-known/cimd",
            broker_public_origin=_PUBLIC_ORIGIN,
            identity_providers=[
                _KEYCLOAK_ENTRY,
                {**_OAUTH21_ENTRY, "alias": "atlas-oidc", "targets": ["b"]},
            ],
        )


def test_identity_providers_oauth21_direct_raises_when_state_key_missing():
    settings = Settings(
        oauth21_client_id="https://mcp.example/.well-known/cimd",
        broker_public_origin=_PUBLIC_ORIGIN,
        identity_providers=[_OAUTH21_ENTRY],
    )
    with pytest.raises(ValueError, match="broker_state_key"):
        settings.validate_server_settings()


def test_identity_providers_oauth21_direct_raises_when_client_id_missing():
    settings = Settings(
        broker_state_key="fake-key",
        broker_public_origin=_PUBLIC_ORIGIN,
        identity_providers=[_OAUTH21_ENTRY],
    )
    with pytest.raises(ValueError, match="oauth21_client_id"):
        settings.validate_server_settings()


def test_identity_providers_oauth21_direct_raises_when_public_origin_missing():
    settings = Settings(
        broker_state_key="fake-key",
        oauth21_client_id="https://mcp.example/.well-known/cimd",
        identity_providers=[_OAUTH21_ENTRY],
    )
    with pytest.raises(ValueError, match="broker_public_origin"):
        settings.validate_server_settings()


def test_a_job_s_settings_parse_without_the_server_s_oauth21_settings(monkeypatch):
    """Issue #753: only the server runs the linking flows, so a job's Settings need no state key, client id, public origin or client secret."""
    monkeypatch.delenv("OAUTH21_CLIENT_SECRET_JUPYTER_HUB", raising=False)

    settings = Settings(identity_providers=[_OAUTH21_ENTRY, _CONFIDENTIAL_ENTRY])

    assert [p.alias for p in settings.identity_providers] == ["a", "jupyter-hub"]


def test_the_server_settings_check_passes_with_every_server_setting(monkeypatch):
    monkeypatch.setenv("OAUTH21_CLIENT_SECRET_JUPYTER_HUB", "s3cret")
    settings = Settings(
        broker_state_key="fake-key",
        oauth21_client_id="https://mcp.example/.well-known/cimd",
        broker_public_origin=_PUBLIC_ORIGIN,
        identity_providers=[_OAUTH21_ENTRY, _CONFIDENTIAL_ENTRY],
    )

    settings.validate_server_settings()


def test_identity_providers_oauth21_direct_raises_when_public_origin_has_trailing_slash():
    with pytest.raises(ValueError, match="trailing slash"):
        Settings(
            broker_state_key="fake-key",
            oauth21_client_id="https://mcp.example/.well-known/cimd",
            broker_public_origin=f"{_PUBLIC_ORIGIN}/",
            identity_providers=[_OAUTH21_ENTRY],
        )


def test_identity_providers_oauth21_direct_raises_when_public_origin_not_http():
    with pytest.raises(ValueError, match="broker_public_origin"):
        Settings(
            broker_state_key="fake-key",
            oauth21_client_id="https://mcp.example/.well-known/cimd",
            broker_public_origin="ftp://mcp-portal.example",
            identity_providers=[_OAUTH21_ENTRY],
        )


@pytest.mark.parametrize(
    ("kwargs", "event"),
    [
        (
            {
                "oauth21_client_id": "https://mcp.example/.well-known/cimd",
                "broker_public_origin": _PUBLIC_ORIGIN,
                "identity_providers": [_OAUTH21_ENTRY],
            },
            "config.oauth21_invalid",
        ),
        (
            {
                "notification_channels": [{"name": "unset-hook", "type": "slack"}],
                "postgres_dsn": "postgresql://u:p@db/af",
            },
            "config.notification_channel_invalid",
        ),
    ],
    ids=["oauth21", "notification-channel"],
)
def test_the_server_settings_check_logs_the_config_event(kwargs, event):
    settings = Settings(**kwargs)

    with (
        structlog.testing.capture_logs() as logs,
        pytest.raises(ValueError, match=r"must be|is unset"),
    ):
        settings.validate_server_settings()

    [logged] = [e for e in logs if e["event"] == event]
    assert logged["log_level"] == "error"


# ---------------------------------------------------------------------------
# oauth21-direct per-provider client registration (client_id + confidential)
# ---------------------------------------------------------------------------

_OWN_CLIENT_ENTRY = {**_OAUTH21_ENTRY, "alias": "own", "client_id": "own-client"}

_CONFIDENTIAL_ENTRY = {
    **_OAUTH21_ENTRY,
    "alias": "jupyter-hub",
    "targets": ["jupyterhub_service"],
    "client_id": "service-af-mcp-platform",
    "confidential": True,
}


def test_oauth21_direct_client_id_defaults_to_none():
    settings = Settings(
        broker_state_key="fake-key",
        oauth21_client_id="https://mcp.example/.well-known/cimd",
        broker_public_origin=_PUBLIC_ORIGIN,
        identity_providers=[_OAUTH21_ENTRY],
    )
    provider = settings.identity_providers[0]
    assert provider.type == "oauth21-direct"
    assert provider.client_id is None
    assert provider.confidential is False
    assert provider.client_secret is None


def test_oauth21_direct_own_client_id_needs_no_cimd_client_id():
    # Every oauth21-direct entry brings its own client_id, so the shared CIMD
    # client_id (OAUTH21_CLIENT_ID) is never used and must not be required.
    settings = Settings(
        broker_state_key="fake-key",
        broker_public_origin=_PUBLIC_ORIGIN,
        identity_providers=[_OWN_CLIENT_ENTRY],
    )
    provider = settings.identity_providers[0]
    assert provider.type == "oauth21-direct"
    assert provider.client_id == "own-client"
    assert provider.client_secret is None


def test_oauth21_direct_cimd_client_id_required_when_any_entry_lacks_client_id():
    settings = Settings(
        broker_state_key="fake-key",
        broker_public_origin=_PUBLIC_ORIGIN,
        identity_providers=[_OWN_CLIENT_ENTRY, _OAUTH21_ENTRY],
    )
    with pytest.raises(ValueError, match="oauth21_client_id"):
        settings.validate_server_settings()


def test_oauth21_direct_confidential_reads_secret_from_alias_env_var(monkeypatch):
    # alias "jupyter-hub": uppercased, every non-alphanumeric -> "_".
    monkeypatch.setenv("OAUTH21_CLIENT_SECRET_JUPYTER_HUB", "s3cret")
    settings = Settings(
        broker_state_key="fake-key",
        broker_public_origin=_PUBLIC_ORIGIN,
        identity_providers=[_CONFIDENTIAL_ENTRY],
    )
    provider = settings.identity_providers[0]
    assert provider.type == "oauth21-direct"
    assert provider.client_secret_env_var == "OAUTH21_CLIENT_SECRET_JUPYTER_HUB"
    assert provider.client_secret is not None
    assert provider.client_secret.get_secret_value() == "s3cret"


@pytest.mark.parametrize("secret", [None, ""])
def test_oauth21_direct_confidential_raises_when_secret_env_missing(
    monkeypatch, secret
):
    if secret is None:
        monkeypatch.delenv("OAUTH21_CLIENT_SECRET_JUPYTER_HUB", raising=False)
    else:
        monkeypatch.setenv("OAUTH21_CLIENT_SECRET_JUPYTER_HUB", secret)
    settings = Settings(
        broker_state_key="fake-key",
        broker_public_origin=_PUBLIC_ORIGIN,
        identity_providers=[_CONFIDENTIAL_ENTRY],
    )
    [provider] = settings.identity_providers
    assert provider.type == "oauth21-direct"
    # The secret is read where it is used: by the server's boot check and by
    # the provider the server builds, never while Settings load.
    with pytest.raises(ValueError, match="OAUTH21_CLIENT_SECRET_JUPYTER_HUB"):
        settings.validate_server_settings()
    with pytest.raises(ValueError, match="OAUTH21_CLIENT_SECRET_JUPYTER_HUB"):
        _ = provider.client_secret


def test_oauth21_direct_confidential_raises_without_own_client_id(monkeypatch):
    monkeypatch.setenv("OAUTH21_CLIENT_SECRET_A", "s3cret")
    with pytest.raises(ValueError, match="client_id"):
        Settings(
            broker_state_key="fake-key",
            oauth21_client_id="https://mcp.example/.well-known/cimd",
            broker_public_origin=_PUBLIC_ORIGIN,
            identity_providers=[{**_OAUTH21_ENTRY, "confidential": True}],
        )


def test_oauth21_direct_public_ignores_secret_env(monkeypatch):
    # Only `confidential: true` opts a provider into client authentication --
    # a stray env var never silently turns a public client confidential.
    monkeypatch.setenv("OAUTH21_CLIENT_SECRET_OWN", "s3cret")
    settings = Settings(
        broker_state_key="fake-key",
        broker_public_origin=_PUBLIC_ORIGIN,
        identity_providers=[_OWN_CLIENT_ENTRY],
    )
    provider = settings.identity_providers[0]
    assert provider.type == "oauth21-direct"
    assert provider.client_secret is None


def test_oauth21_direct_client_secret_is_not_accepted_from_json():
    # The secret only ever comes from the environment, never from the
    # IDENTITY_PROVIDERS JSON, which the chart renders as a plain env value.
    settings = Settings(
        broker_state_key="fake-key",
        broker_public_origin=_PUBLIC_ORIGIN,
        identity_providers=[{**_OWN_CLIENT_ENTRY, "client_secret": "leaked"}],
    )
    provider = settings.identity_providers[0]
    assert provider.type == "oauth21-direct"
    assert provider.client_secret is None


def test_oauth21_direct_raises_when_two_confidential_aliases_share_env_var(
    monkeypatch,
):
    # "jupyter-hub" and "jupyter_hub" are both valid aliases and both map to
    # the same env var; silently sharing one secret between two providers is
    # never intended.
    monkeypatch.setenv("OAUTH21_CLIENT_SECRET_JUPYTER_HUB", "s3cret")
    settings = Settings(
        broker_state_key="fake-key",
        broker_public_origin=_PUBLIC_ORIGIN,
        identity_providers=[
            _CONFIDENTIAL_ENTRY,
            {**_CONFIDENTIAL_ENTRY, "alias": "jupyter_hub"},
        ],
    )
    with pytest.raises(ValueError, match="OAUTH21_CLIENT_SECRET_JUPYTER_HUB"):
        settings.validate_server_settings()


# ---------------------------------------------------------------------------
# Vault backend config. Every Vault-backed store (TokenStore, TokenRegistry
# (issue #115), PrincipalCache (issue #144 step 2b), MaintenanceMode) shares
# the same vault_addr/vault_auth_role validation.
# ---------------------------------------------------------------------------

_VAULT_BACKEND_SETTINGS = [
    "token_store_backend",
    "token_registry_backend",
    "principal_cache_backend",
    "maintenance_mode_backend",
]


@pytest.mark.parametrize("backend_setting", _VAULT_BACKEND_SETTINGS)
def test_vault_config_ok_when_backend_is_in_memory(backend_setting):
    settings = Settings(**{backend_setting: "in_memory"})

    assert getattr(settings, backend_setting) == "in_memory"


@pytest.mark.parametrize("backend_setting", _VAULT_BACKEND_SETTINGS)
def test_vault_config_ok_when_backend_vault_and_addr_and_role_set(backend_setting):
    settings = Settings(
        **{backend_setting: "vault"},
        vault_addr="https://vault.example",
        vault_kv_root="mcp",
        vault_auth_role="af-mcp-broker",
    )

    assert getattr(settings, backend_setting) == "vault"
    assert settings.vault_addr == "https://vault.example"


@pytest.mark.parametrize("backend_setting", _VAULT_BACKEND_SETTINGS)
def test_vault_config_raises_when_backend_vault_and_addr_missing(backend_setting):
    with pytest.raises(ValueError, match="vault_addr"):
        Settings(**{backend_setting: "vault"}, vault_auth_role="af-mcp-broker")


@pytest.mark.parametrize("backend_setting", _VAULT_BACKEND_SETTINGS)
def test_vault_config_raises_when_backend_vault_and_auth_role_missing(
    backend_setting,
):
    with pytest.raises(ValueError, match="vault_auth_role"):
        Settings(**{backend_setting: "vault"}, vault_addr="https://vault.example")


def test_token_sweep_grace_seconds_defaults_to_seven_days():
    assert Settings().token_sweep_grace_seconds == 7 * 24 * 60 * 60


def test_offboarding_defaults_to_a_fourteen_day_dry_run():
    settings = Settings()
    assert settings.offboarding_grace_days == 14
    assert settings.offboarding_dry_run is True


def test_offboarding_grace_days_must_not_be_negative():
    with pytest.raises(ValueError, match="offboarding_grace_days"):
        Settings(offboarding_grace_days=-1)


# ---------------------------------------------------------------------------
# /mcp aggregator transport mode (issue #128)
# ---------------------------------------------------------------------------


def test_mcp_stateless_http_defaults_to_true():
    # Safe-by-default at any replica count -- see app.py's startup check.
    assert Settings().mcp_stateless_http is True


def test_mcp_stateless_http_env_var_still_works(monkeypatch):
    monkeypatch.setenv("MCP_STATELESS_HTTP", "false")
    assert Settings().mcp_stateless_http is False


def test_mcp_replica_count_defaults_to_none():
    assert Settings().mcp_replica_count is None


def test_mcp_replica_count_env_var_still_works(monkeypatch):
    monkeypatch.setenv("MCP_REPLICA_COUNT", "3")
    monkeypatch.setenv("ALLOW_PER_REPLICA_STATE", "true")
    assert Settings().mcp_replica_count == 3


def test_builtin_service_name_defaults_and_env_override(monkeypatch):
    """The builtin gateway service name (issue #240) defaults to
    registry.BUILTIN_SERVICE_NAME and is overridable via BUILTIN_SERVICE_NAME."""

    assert Settings().builtin_service_name == BUILTIN_SERVICE_NAME
    monkeypatch.setenv("BUILTIN_SERVICE_NAME", "facility_service")
    assert Settings().builtin_service_name == "facility_service"


# ---------------------------------------------------------------------------
# broker-issued identity providers (issue #162) — the AF Broker Identity
# Token's config surface: discriminated-union parsing and the signing-key /
# issuer / TTL settings the issuer core reads. Per-target token options
# (audience, requires_posix) do not live here: they are on the service
# entry (ServiceSpec, issue #257), so the provider config is just alias +
# targets + portal metadata.
# ---------------------------------------------------------------------------

_BROKER_ISSUED_ENTRY = {
    "type": "broker-issued",
    "alias": "af-native",
    "targets": ["condor-token-service", "jupyter-mcp"],
}


def test_identity_providers_broker_issued_parses():
    settings = Settings(identity_providers=[_BROKER_ISSUED_ENTRY])

    (cfg,) = settings.identity_providers
    assert cfg.type == "broker-issued"
    assert cfg.alias == "af-native"
    assert cfg.targets == ["condor-token-service", "jupyter-mcp"]


def test_identity_providers_broker_issued_ignores_stray_target_options():
    """target_options belong on the service entry (issue #257); a leftover key
    on the provider entry is harmlessly ignored, not a parse error, so a
    mid-migration config still boots."""
    settings = Settings(
        identity_providers=[
            {
                **_BROKER_ISSUED_ENTRY,
                "target_options": {"jupyter-mcp": {"audience": "jupyter"}},
            }
        ]
    )

    (cfg,) = settings.identity_providers
    assert not hasattr(cfg, "target_options")


def test_identity_providers_broker_issued_needs_no_oauth21_settings():
    # Unlike oauth21-direct, a broker-issued entry has no dependent
    # broker_state_key/oauth21_client_id/broker_public_origin requirement at
    # Settings level -- the signing-key check lives in app.py's lifespan,
    # where the key file is actually loaded.
    settings = Settings(identity_providers=[_BROKER_ISSUED_ENTRY])

    assert [p.alias for p in settings.identity_providers] == ["af-native"]


def test_broker_token_ttl_defaults_to_600():
    # 600 = 2x the credential layer's default min-remaining floor (300s) --
    # see the Settings field comment for why a TTL at or below that floor
    # would defeat the CredentialCache entirely.
    assert Settings().broker_token_ttl_seconds == 600


def test_broker_token_ttl_rejects_nonpositive():
    with pytest.raises(ValueError, match="broker_token_ttl_seconds"):
        Settings(broker_token_ttl_seconds=0)


def test_broker_token_effective_issuer_falls_back_to_public_origin():
    settings = Settings(broker_public_origin="https://mcp.example.com")
    assert settings.broker_token_effective_issuer == "https://mcp.example.com"


def test_broker_token_effective_issuer_prefers_explicit_setting():
    settings = Settings(
        broker_public_origin="https://mcp.example.com",
        broker_token_issuer="https://issuer.example.com",
    )
    assert settings.broker_token_effective_issuer == "https://issuer.example.com"


def test_broker_signing_key_file_defaults_to_unset():
    settings = Settings()
    assert settings.broker_signing_key_file == ""
    assert settings.broker_additional_public_keys_dir == ""


# ---------------------------------------------------------------------------
# condor-token identity providers (issue #169) — CondorTokenProvider's config
# surface: discriminated-union parsing, the required service URL, and the
# audience default.
# ---------------------------------------------------------------------------

_CONDOR_TOKEN_ENTRY = {
    "type": "condor-token",
    "alias": "condor",
    "targets": ["condor-mcp"],
    "service_url": "http://condor-token-service.af-mcp.svc:8080",
}


def test_identity_providers_condor_token_parses():
    settings = Settings(identity_providers=[_CONDOR_TOKEN_ENTRY])

    (cfg,) = settings.identity_providers
    assert cfg.type == "condor-token"
    assert cfg.alias == "condor"
    assert cfg.targets == ["condor-mcp"]
    assert str(cfg.service_url).rstrip("/") == (
        "http://condor-token-service.af-mcp.svc:8080"
    )
    assert cfg.audience == "condor-token-service"


def test_identity_providers_condor_token_requires_service_url():
    """A condor-token entry without a service URL is unusable -- fail
    construction loudly instead of failing at first request."""
    entry = {k: v for k, v in _CONDOR_TOKEN_ENTRY.items() if k != "service_url"}
    with pytest.raises(ValueError, match="service_url"):
        Settings(identity_providers=[entry])


def test_identity_providers_condor_token_audience_is_overridable():
    settings = Settings(
        identity_providers=[
            {**_CONDOR_TOKEN_ENTRY, "audience": "condor-token-service-dev"}
        ]
    )

    (cfg,) = settings.identity_providers
    assert cfg.audience == "condor-token-service-dev"


# krb5-token identity providers (issue #274) -- KrbTokenProvider's config --
# and servicex-token identity providers (issue #295) -- ServiceXProvider's
# config. Both are token-service entries with the same required fields.
_TOKEN_SERVICE_ENTRIES = pytest.mark.parametrize(
    ("provider_type", "alias", "display_name", "enables"),
    [
        pytest.param(
            "krb5-token",
            "krb5",
            "CERN Kerberos ticket",
            "Kerberos-authenticated access",
            id="krb5-token",
        ),
        pytest.param(
            "servicex-token",
            "servicex",
            "ServiceX access token",
            "ServiceX on-demand data delivery",
            id="servicex-token",
        ),
    ],
)


@_TOKEN_SERVICE_ENTRIES
def test_token_service_provider_config_parses(
    provider_type, alias, display_name, enables
):
    settings = Settings(
        identity_providers=[
            {
                "type": provider_type,
                "alias": alias,
                "display_name": display_name,
                "enables": enables,
                "targets": ["some-service"],
                "service_url": f"http://{provider_type}-service.invalid",
            }
        ],
        **_VAULT_ENV,
    )
    (cfg,) = settings.identity_providers
    assert cfg.type == provider_type
    assert cfg.alias == alias
    assert cfg.targets == ["some-service"]
    assert str(cfg.service_url) == f"http://{provider_type}-service.invalid/"
    assert cfg.audience == f"{provider_type}-service"  # default


@_TOKEN_SERVICE_ENTRIES
def test_token_service_provider_config_requires_service_url(
    provider_type, alias, display_name, enables
):
    valid_entry = {
        "type": provider_type,
        "alias": alias,
        "display_name": display_name,
        "enables": enables,
        "targets": ["some-service"],
        "service_url": f"http://{provider_type}-service.invalid",
    }
    entry = {k: v for k, v in valid_entry.items() if k != "service_url"}
    with pytest.raises(ValueError, match="service_url"):
        Settings(identity_providers=[entry], **_VAULT_ENV)


@_TOKEN_SERVICE_ENTRIES
def test_vault_config_required_by_token_service_entry(
    provider_type, alias, display_name, enables
):
    """service_url is mandatory on every token-service entry, and a given
    entry can't declare ahead of time whether any caller will ever request
    its optional "remember" persistence (krb5-token) or the refresh token it
    vaults has no in-memory fallback (servicex-token) -- so Vault is
    required unconditionally."""
    entry = {
        "type": provider_type,
        "alias": alias,
        "targets": ["some-service"],
        "service_url": f"http://{provider_type}-service.invalid",
    }
    with pytest.raises(ValueError, match="vault_addr"):
        Settings(identity_providers=[entry])
    with pytest.raises(ValueError, match="vault_auth_role"):
        Settings(identity_providers=[entry], vault_addr="https://vault.example")


# ---------------------------------------------------------------------------
# x509 identity providers — X509Provider's config surface, replacing the
# global VOMS_TOKEN_SERVICE_URL special case (which crash-looped a broker
# whose operator intuitively wrote an identityProviders entry for the voms
# service: `union_tag_invalid`, no such type existed). Discriminated-union
# parsing, the voms/valid defaults, and the Vault-connection coupling.
# ---------------------------------------------------------------------------

_X509_ENTRY = {
    "type": "x509",
    "voms": "atlas",
    "alias": "x509",
    "targets": ["ami"],
    "service_url": "http://voms-token-service.af-mcp.svc:8080",
}

_VAULT_ENV = {
    "vault_addr": "https://vault.example",
    "vault_auth_role": "broker",
    "vault_kv_root": "mcp",
}


def test_identity_providers_x509_parses():
    settings = Settings(identity_providers=[_X509_ENTRY], **_VAULT_ENV)

    (cfg,) = settings.identity_providers
    assert cfg.type == "x509"
    assert cfg.alias == "x509"
    assert cfg.targets == ["ami"]
    assert str(cfg.service_url).rstrip("/") == (
        "http://voms-token-service.af-mcp.svc:8080"
    )
    # Defaults match the voms-token-service contract (its own
    # DEFAULT_VOMS/DEFAULT_VALID/EXPECTED_AUDIENCE).
    assert cfg.voms == "atlas"
    assert cfg.valid == "192:00"
    assert cfg.audience == "voms-token-service"


def test_identity_providers_x509_voms_and_valid_are_overridable():
    settings = Settings(
        identity_providers=[{**_X509_ENTRY, "voms": "dune", "valid": "24:00"}],
        **_VAULT_ENV,
    )

    (cfg,) = settings.identity_providers
    assert cfg.voms == "dune"
    assert cfg.valid == "24:00"


def test_identity_providers_multiple_x509_entries_are_expressible():
    """Two entries with different service URLs/VOs — a functional gain over
    the single global env var, which could only ever describe one service."""
    settings = Settings(
        identity_providers=[
            _X509_ENTRY,
            {
                "type": "x509",
                "alias": "x509-dune",
                "targets": ["dune-mcp"],
                "service_url": "http://voms-token-service-dune.af-mcp.svc:8080",
                "voms": "dune",
            },
        ],
        **_VAULT_ENV,
    )

    atlas, dune = settings.identity_providers
    assert atlas.voms == "atlas"
    assert dune.voms == "dune"
    assert str(atlas.service_url) != str(dune.service_url)


def test_identity_providers_x509_requires_service_url():
    """voms-token-service is the only x509 mint path, so every entry names it."""
    entry = {k: v for k, v in _X509_ENTRY.items() if k != "service_url"}
    with pytest.raises(ValueError, match="service_url"):
        Settings(identity_providers=[entry], **_VAULT_ENV)


def test_vault_config_required_by_x509_entry():
    """x509 persists proxies and passphrases in Vault (there is no in-memory
    fallback), so an x509 entry implies the x509 store."""
    with pytest.raises(ValueError, match="vault_addr"):
        Settings(identity_providers=[_X509_ENTRY])
    with pytest.raises(ValueError, match="vault_auth_role"):
        Settings(identity_providers=[_X509_ENTRY], vault_addr="https://vault.example")


# ---------------------------------------------------------------------------
# Metering backend selection (metering.py's MeteringBackend seam)
# ---------------------------------------------------------------------------


def test_metering_backend_defaults_to_in_process():
    assert Settings().metering_backend == "in_process"


def test_metering_backend_rejects_unknown_value():
    """The Literal is single-valued on purpose: a value must never be
    accepted before its backend implementation exists (fail-closed)."""
    with pytest.raises(ValueError, match="metering_backend"):
        Settings(metering_backend="taskiq")


# ---------------------------------------------------------------------------
# Usage store selection (usage/ -- per-user usage accounting, PR C)
# ---------------------------------------------------------------------------


def test_usage_store_backend_defaults_to_in_memory():
    settings = Settings()
    assert settings.usage_store_backend == "in_memory"
    assert settings.postgres_dsn is None


def test_usage_store_postgres_ok_when_dsn_set():
    settings = Settings(
        usage_store_backend="postgres",
        postgres_dsn="postgresql://broker:pw@pg.example/af",
    )

    assert settings.usage_store_backend == "postgres"
    assert settings.postgres_dsn is not None
    assert (
        settings.postgres_dsn.get_secret_value()
        == "postgresql://broker:pw@pg.example/af"
    )


def test_usage_store_postgres_raises_when_dsn_missing():
    with pytest.raises(
        ValueError, match=r"POSTGRES_DSN.*usage_store_backend \(USAGE_STORE_BACKEND\)"
    ):
        Settings(usage_store_backend="postgres")


def test_usage_store_rejects_unknown_backend():
    with pytest.raises(ValueError, match="usage_store_backend"):
        Settings(usage_store_backend="mysql")


# ---------------------------------------------------------------------------
# Admin access is the admin permission in policy.yaml; ADMIN_GROUP is gone
# ---------------------------------------------------------------------------


def test_a_leftover_admin_group_refuses_to_boot(monkeypatch):
    monkeypatch.setenv("ADMIN_GROUP", "af-admins")
    with pytest.raises(ValueError, match=r"ADMIN_GROUP .* was removed") as exc_info:
        Settings()
    assert "group_permissions" in str(exc_info.value)


def test_an_empty_admin_group_is_not_a_leftover(monkeypatch):
    monkeypatch.setenv("ADMIN_GROUP", "")
    Settings()


def test_a_leftover_admin_user_display_name_attributes_refuses_to_boot(monkeypatch):
    monkeypatch.setenv("ADMIN_USER_DISPLAY_NAME_ATTRIBUTES", "firstName")
    with pytest.raises(
        ValueError, match=r"ADMIN_USER_DISPLAY_NAME_ATTRIBUTES .* was renamed"
    ) as exc_info:
        Settings()
    assert "DISPLAY_NAME_ATTRIBUTES" in str(exc_info.value).replace(
        "ADMIN_USER_DISPLAY_NAME_ATTRIBUTES", ""
    )


@pytest.mark.parametrize(
    "name",
    ["USAGE_POSTGRES_DSN", "MAINTENANCE_MODE_POSTGRES_DSN", "FEEDBACK_POSTGRES_DSN"],
)
def test_a_leftover_feature_postgres_dsn_refuses_to_boot(monkeypatch, name):
    """One platform database: the per-feature DSNs were replaced by POSTGRES_DSN."""
    monkeypatch.setenv(name, "postgresql://u:p@db/af")
    with pytest.raises(ValueError, match=rf"{name} .* was replaced") as exc_info:
        Settings()
    assert "POSTGRES_DSN (chart value broker.postgres.existingSecret)" in str(
        exc_info.value
    )


def test_postgres_dsn_parses_from_env(monkeypatch):
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://u:p@db/af")
    settings = Settings()
    assert settings.postgres_dsn is not None
    assert settings.postgres_dsn.get_secret_value() == "postgresql://u:p@db/af"


def test_every_feature_needing_postgres_is_named_in_one_error():
    with pytest.raises(ValueError, match="POSTGRES_DSN") as exc_info:
        Settings(
            usage_store_backend="postgres",
            maintenance_mode_backend="postgres",
            feedback_enabled=True,
        )
    message = str(exc_info.value)
    for setting in (
        "USAGE_STORE_BACKEND",
        "MAINTENANCE_MODE_BACKEND",
        "FEEDBACK_ENABLED",
    ):
        assert setting in message


def test_an_empty_postgres_dsn_counts_as_unset():
    with pytest.raises(ValueError, match="POSTGRES_DSN"):
        Settings(usage_store_backend="postgres", postgres_dsn="")


# ---------------------------------------------------------------------------
# Maintenance mode backend
# ---------------------------------------------------------------------------


def test_maintenance_mode_backend_defaults_to_in_memory():
    settings = Settings()
    assert settings.maintenance_mode_backend == "in_memory"


def test_maintenance_mode_postgres_ok_when_dsn_set():
    settings = Settings(
        maintenance_mode_backend="postgres",
        postgres_dsn="postgresql://broker:pw@pg.example/af",
    )

    assert settings.maintenance_mode_backend == "postgres"


def test_maintenance_mode_postgres_raises_when_dsn_missing():
    with pytest.raises(
        ValueError,
        match=r"POSTGRES_DSN.*maintenance_mode_backend \(MAINTENANCE_MODE_BACKEND\)",
    ):
        Settings(maintenance_mode_backend="postgres")


def test_maintenance_mode_rejects_unknown_backend():
    with pytest.raises(ValueError, match="maintenance_mode_backend"):
        Settings(maintenance_mode_backend="mysql")


# ---------------------------------------------------------------------------
# Feedback inbox (#587)
# ---------------------------------------------------------------------------


def test_feedback_is_off_by_default():
    assert Settings().feedback_enabled is False


def test_feedback_enabled_with_the_platform_dsn_is_ok():
    settings = Settings(
        feedback_enabled=True, postgres_dsn="postgresql://broker:pw@pg.example/af"
    )
    assert settings.feedback_enabled is True


def test_feedback_enabled_without_the_platform_dsn_refuses_to_boot():
    """Reports must survive a restart, so there is no in-memory fallback."""
    with pytest.raises(
        ValueError, match=r"POSTGRES_DSN.*feedback_enabled \(FEEDBACK_ENABLED\)"
    ):
        Settings(feedback_enabled=True)


def test_feedback_disabled_needs_no_dsn():
    assert Settings(feedback_enabled=False).feedback_enabled is False


# ---------------------------------------------------------------------------
# HTCondor credmon integration (docs/credmon.md)
# ---------------------------------------------------------------------------


def test_credmon_disabled_needs_no_htcondor_api_settings():
    assert Settings(credmon_enabled=False).credmon_api is None


def test_credmon_enabled_with_htcondor_api_settings_is_ok():
    settings = Settings(
        credmon_enabled=True,
        credmon_htcondor_api_url="https://htcondor-api.example",
        credmon_htcondor_api_token_file="/var/run/secrets/credmon/token",
        credmon_user_domain="af.example.org",
        token_store_backend="vault",
        **_VAULT_ENV,
    )

    credmon_api = settings.credmon_api
    assert credmon_api is not None
    assert credmon_api.user_domain == "af.example.org"


def test_credmon_enabled_raises_without_user_domain():
    """credd rejects a bare unixname with "not in user@domain format"."""
    with pytest.raises(ValueError, match="credmon_user_domain"):
        Settings(
            credmon_enabled=True,
            credmon_htcondor_api_url="https://htcondor-api.example",
            credmon_htcondor_api_token_file="/var/run/secrets/credmon/token",
        )


def test_credmon_enabled_raises_without_htcondor_api_url():
    with pytest.raises(ValueError, match="credmon_htcondor_api_url"):
        Settings(
            credmon_enabled=True,
            credmon_htcondor_api_token_file="/var/run/secrets/credmon/token",
            credmon_user_domain="af.example.org",
        )


def test_credmon_enabled_raises_without_htcondor_api_token_file():
    with pytest.raises(ValueError, match="credmon_htcondor_api_token_file"):
        Settings(
            credmon_enabled=True,
            credmon_htcondor_api_url="https://htcondor-api.example",
            credmon_user_domain="af.example.org",
        )


def test_credmon_top_token_ttl_must_exceed_sync_interval():
    """A top token that expires before the next cycle replaces it would leave
    every job without credentials for the gap."""
    with pytest.raises(ValueError, match="credmon_top_token_ttl_seconds"):
        Settings(
            credmon_top_token_ttl_seconds=3600, credmon_sync_interval_seconds=14400
        )


def test_mcp_list_timeout_defaults_to_ten_seconds_and_reads_env(monkeypatch):
    assert Settings().mcp_list_timeout_seconds == pytest.approx(10.0)
    monkeypatch.setenv("MCP_LIST_TIMEOUT_SECONDS", "4.5")
    assert Settings().mcp_list_timeout_seconds == pytest.approx(4.5)


@pytest.mark.parametrize("value", ["0", "-1"])
def test_mcp_list_timeout_must_be_positive(monkeypatch, value):
    monkeypatch.setenv("MCP_LIST_TIMEOUT_SECONDS", value)
    with pytest.raises(ValueError, match="mcp_list_timeout_seconds"):
        Settings()


def test_shared_state_key_prefix_defaults_to_the_historical_namespace():
    assert Settings().shared_state_key_prefix == "af-mcp:"


def test_shared_state_key_prefix_env_var(monkeypatch):
    monkeypatch.setenv("SHARED_STATE_KEY_PREFIX", "release-a:")
    assert Settings().shared_state_key_prefix == "release-a:"


def test_multiple_replicas_without_shared_state_refuse_to_start(monkeypatch):
    monkeypatch.setenv("MCP_REPLICA_COUNT", "2")
    with pytest.raises(ValueError, match="SHARED_STATE_URL"):
        Settings()


@pytest.mark.parametrize(
    "env",
    [
        {"MCP_REPLICA_COUNT": "2", "SHARED_STATE_URL": "redis://cache:6379/0"},
        {"MCP_REPLICA_COUNT": "2", "ALLOW_PER_REPLICA_STATE": "true"},
        {"MCP_REPLICA_COUNT": "1"},
        {},  # replica count unknown (local dev): nothing to refuse
    ],
)
def test_replica_state_guard_passes(monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    settings = Settings()

    assert settings.mcp_replica_count == (
        int(env["MCP_REPLICA_COUNT"]) if "MCP_REPLICA_COUNT" in env else None
    )


def test_usage_batch_settings_default_and_read_env(monkeypatch):
    assert Settings().usage_batch_max == 100
    assert Settings().usage_batch_interval_ms == 1000
    monkeypatch.setenv("USAGE_BATCH_MAX", "7")
    monkeypatch.setenv("USAGE_BATCH_INTERVAL_MS", "250")
    assert Settings().usage_batch_max == 7
    assert Settings().usage_batch_interval_ms == 250


def test_usage_retention_days_default_and_read_env(monkeypatch):
    assert Settings().usage_retention_days == 365
    monkeypatch.setenv("USAGE_RETENTION_DAYS", "0")
    assert Settings().usage_retention_days == 0


def test_usage_retention_days_rejects_negative():
    with pytest.raises(ValueError, match="usage_retention_days"):
        Settings(usage_retention_days=-1)


def test_a_leftover_usage_rollup_interval_refuses_to_boot(monkeypatch):
    """The rollup runs as a CronJob (af-mcp-broker usage rollup) on a schedule, not on a per-replica interval."""
    monkeypatch.setenv("USAGE_ROLLUP_INTERVAL_SECONDS", "3600")
    with pytest.raises(
        ValueError, match=r"USAGE_ROLLUP_INTERVAL_SECONDS .* was removed"
    ) as exc_info:
        Settings()
    assert "broker.usage.rollupSchedule" in str(exc_info.value)


@pytest.mark.parametrize("name", ["usage_batch_max", "usage_batch_interval_ms"])
@pytest.mark.parametrize("value", [0, -1])
def test_usage_batch_settings_must_be_positive(name, value):
    with pytest.raises(ValueError, match=name):
        Settings(**{name: value})


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param("/example/af", ["/example/af"], id="single"),
        pytest.param(
            "/example/af, /example/ops", ["/example/af", "/example/ops"], id="trimmed"
        ),
        pytest.param("a,,b, ,", ["a", "b"], id="empty-entries-dropped"),
        pytest.param("", [], id="empty-string"),
        pytest.param("  ,  ", [], id="only-separators"),
    ],
)
def test_access_groups_parses_a_comma_list_from_the_environment(
    monkeypatch, raw, expected
):
    monkeypatch.setenv("ACCESS_GROUPS", raw)
    assert Settings().access_groups == expected


def test_access_groups_defaults_to_empty():
    assert Settings().access_groups == []


def test_access_groups_accepts_a_list_and_normalises_entries():
    assert Settings(access_groups=[" a ", "", "b"]).access_groups == ["a", "b"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param("firstName", ["firstName"], id="single"),
        pytest.param("firstName, lastName", ["firstName", "lastName"], id="trimmed"),
        pytest.param("a,,b, ,", ["a", "b"], id="empty-entries-dropped"),
        pytest.param("", [], id="empty-string"),
    ],
)
def test_display_name_attributes_parses_a_comma_list_from_the_environment(
    monkeypatch, raw, expected
):
    monkeypatch.setenv("DISPLAY_NAME_ATTRIBUTES", raw)
    assert Settings().display_name_attributes == expected


def test_display_name_attributes_defaults_to_first_and_last_name():
    assert Settings().display_name_attributes == ["firstName", "lastName"]


def test_display_name_attributes_accepts_a_list_and_normalises_entries():
    settings = Settings(display_name_attributes=[" a ", "", "b"])
    assert settings.display_name_attributes == ["a", "b"]


def test_feedback_allows_one_report_per_ten_minutes_by_default():
    assert Settings().feedback_submit_interval_seconds == 600


def test_a_negative_feedback_submit_interval_is_rejected():
    with pytest.raises(ValueError, match="greater than or equal to 0"):
        Settings(feedback_submit_interval_seconds=-1)


# ---------------------------------------------------------------------------
# Notification channels (#587)
# ---------------------------------------------------------------------------

_SLACK_WEBHOOK = "https://hooks.slack.example/services/T0/B0/xyz"
# Notification channels need the platform database their outbox lives in.
_DSN = "postgresql://u:p@db/af"


def test_no_notification_channels_by_default():
    settings = Settings()
    assert settings.notification_channels == []
    assert settings.feedback_notify_channels == []
    assert settings.feedback_notify_events == ["submitted"]


def test_a_channel_reads_its_webhook_from_its_own_env_var(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_SLACK_OPS", _SLACK_WEBHOOK)
    monkeypatch.setenv(
        "NOTIFICATION_CHANNELS", '[{"name": "slack-ops", "type": "slack"}]'
    )
    monkeypatch.setenv("POSTGRES_DSN", _DSN)

    [channel] = Settings().notification_channels

    assert channel.name == "slack-ops"
    assert channel.type == "slack"
    assert channel.webhook_env_var == "NOTIFICATION_WEBHOOK_URL_SLACK_OPS"
    assert channel.webhook_url.get_secret_value() == _SLACK_WEBHOOK


def test_a_channel_without_its_webhook_refuses_to_boot(monkeypatch):
    monkeypatch.delenv("NOTIFICATION_WEBHOOK_URL_SLACK_OPS", raising=False)
    settings = Settings(
        notification_channels=[{"name": "slack-ops", "type": "slack"}],
        postgres_dsn=_DSN,
    )
    with pytest.raises(ValueError, match="NOTIFICATION_WEBHOOK_URL_SLACK_OPS"):
        settings.validate_server_settings()


def test_a_plain_http_webhook_refuses_to_boot(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_SLACK_OPS", "http://hooks.example/x")
    settings = Settings(
        notification_channels=[{"name": "slack-ops", "type": "slack"}],
        postgres_dsn=_DSN,
    )
    with pytest.raises(ValueError, match="https"):
        settings.validate_server_settings()
    [channel] = settings.notification_channels
    with pytest.raises(ValueError, match="https"):
        _ = channel.webhook_url


def test_a_job_s_settings_parse_without_the_channels_credentials(monkeypatch):
    """Issue #753: only the server's delivery worker sends, so a job that enqueues (the daily report) needs no webhook URL or API key."""
    monkeypatch.delenv("NOTIFICATION_WEBHOOK_URL_OPS", raising=False)
    monkeypatch.delenv("NOTIFICATION_MAILGUN_API_KEY_TRIAGE_MAIL", raising=False)

    settings = Settings(
        notification_channels=[{"name": "ops", "type": "slack"}, _mailgun_channel()],
        report_daily_channels=["ops", "triage-mail"],
        postgres_dsn=_DSN,
    )

    assert [c.name for c in settings.notification_channels] == ["ops", "triage-mail"]


@pytest.mark.parametrize("name", ["Slack", "slack_ops", "-slack", ""])
def test_a_channel_name_must_be_lowercase_words_and_hyphens(monkeypatch, name):
    with pytest.raises(ValueError, match="name"):
        Settings(notification_channels=[{"name": name, "type": "slack"}])


def test_an_unknown_channel_type_refuses_to_boot():
    with pytest.raises(ValueError, match="type"):
        Settings(notification_channels=[{"name": "ops", "type": "email"}])


def test_two_channels_with_one_name_refuse_to_boot(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_OPS", _SLACK_WEBHOOK)
    with pytest.raises(ValueError, match="ops"):
        Settings(
            notification_channels=[
                {"name": "ops", "type": "slack"},
                {"name": "ops", "type": "mattermost"},
            ],
            postgres_dsn=_DSN,
        )


def test_feedback_notify_lists_parse_from_comma_separated_env(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_OPS", _SLACK_WEBHOOK)
    monkeypatch.setenv("NOTIFICATION_CHANNELS", '[{"name": "ops", "type": "slack"}]')
    monkeypatch.setenv("FEEDBACK_NOTIFY_CHANNELS", "ops")
    monkeypatch.setenv("FEEDBACK_NOTIFY_EVENTS", "submitted")
    monkeypatch.setenv("POSTGRES_DSN", _DSN)

    settings = Settings()

    assert settings.feedback_notify_channels == ["ops"]
    assert settings.feedback_notify_events == ["submitted"]


def test_feedback_naming_an_undefined_channel_refuses_to_boot():
    with pytest.raises(ValueError, match=r"FEEDBACK_NOTIFY_CHANNELS.*'ops'"):
        Settings(feedback_notify_channels=["ops"])


def test_an_unknown_feedback_notify_event_refuses_to_boot():
    with pytest.raises(ValueError, match=r"FEEDBACK_NOTIFY_EVENTS.*'status_changed'"):
        Settings(feedback_notify_events=["status_changed"])


# The daily status report (#662)


def test_the_daily_report_sends_nowhere_and_names_no_one_by_default():
    settings = Settings()
    assert settings.report_daily_channels == []
    assert settings.report_daily_include_users is False
    assert settings.report_gateway_host == ""


def test_the_daily_report_settings_parse_from_env(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_OPS", _SLACK_WEBHOOK)
    monkeypatch.setenv("NOTIFICATION_CHANNELS", '[{"name": "ops", "type": "slack"}]')
    monkeypatch.setenv("FEEDBACK_ENABLED", "true")
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://u:p@db/af")
    monkeypatch.setenv("REPORT_DAILY_CHANNELS", " ops ,")
    monkeypatch.setenv("REPORT_DAILY_INCLUDE_USERS", "true")
    monkeypatch.setenv("REPORT_GATEWAY_HOST", "mcp.example.org")

    settings = Settings()

    assert settings.report_daily_channels == ["ops"]
    assert settings.report_daily_include_users is True
    assert settings.report_gateway_host == "mcp.example.org"


def test_the_daily_report_naming_an_undefined_channel_refuses_to_boot():
    with pytest.raises(ValueError, match=r"REPORT_DAILY_CHANNELS.*'ops'"):
        Settings(
            report_daily_channels=["ops"],
            feedback_enabled=True,
            postgres_dsn="postgresql://u:p@db/af",
        )


def test_the_daily_report_without_the_platform_dsn_refuses_to_boot(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_OPS", _SLACK_WEBHOOK)
    with pytest.raises(
        ValueError,
        match=r"POSTGRES_DSN.*report_daily_channels \(REPORT_DAILY_CHANNELS\)",
    ):
        Settings(
            notification_channels=[{"name": "ops", "type": "slack"}],
            report_daily_channels=["ops"],
            feedback_enabled=True,
        )


def test_the_daily_report_boots_without_the_feedback_inbox(monkeypatch):
    """The outbox stands on its own (#666): the report needs channels and the platform database, not FEEDBACK_ENABLED."""
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_OPS", _SLACK_WEBHOOK)

    settings = Settings(
        notification_channels=[{"name": "ops", "type": "slack"}],
        report_daily_channels=["ops"],
        postgres_dsn=_DSN,
    )

    assert settings.feedback_enabled is False
    assert settings.report_daily_channels == ["ops"]


def test_notification_channels_without_the_platform_dsn_refuse_to_boot(monkeypatch):
    """The outbox the channels are delivered from lives in the platform database."""
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_OPS", _SLACK_WEBHOOK)
    with pytest.raises(
        ValueError,
        match=r"POSTGRES_DSN.*notification_channels \(NOTIFICATION_CHANNELS\)",
    ):
        Settings(notification_channels=[{"name": "ops", "type": "slack"}])


# Mailgun channels (#606)

_MAILGUN = {
    "domain": "mg.example.org",
    "from": "AF gateway <noreply@mg.example.org>",
    "to": ["triage@example.org", "ops@example.org"],
}


def _mailgun_channel(**mailgun: object) -> dict[str, object]:
    return {"name": "triage-mail", "type": "mailgun", "mailgun": _MAILGUN | mailgun}


def test_a_mailgun_channel_reads_its_api_key_from_its_own_env_var(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_MAILGUN_API_KEY_TRIAGE_MAIL", "key-123")
    monkeypatch.setenv(
        "NOTIFICATION_CHANNELS",
        json.dumps([_mailgun_channel(api_base_url="https://api.eu.mailgun.net")]),
    )
    monkeypatch.setenv("POSTGRES_DSN", _DSN)

    [channel] = Settings().notification_channels

    assert channel.type == "mailgun"
    assert channel.api_key_env_var == "NOTIFICATION_MAILGUN_API_KEY_TRIAGE_MAIL"
    assert channel.api_key.get_secret_value() == "key-123"
    assert channel.mailgun is not None
    assert channel.mailgun.domain == "mg.example.org"
    assert channel.mailgun.sender == "AF gateway <noreply@mg.example.org>"
    assert channel.mailgun.recipients == ["triage@example.org", "ops@example.org"]
    assert (
        channel.mailgun.messages_url
        == "https://api.eu.mailgun.net/v3/mg.example.org/messages"
    )


def test_a_mailgun_channel_defaults_to_the_us_region(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_MAILGUN_API_KEY_TRIAGE_MAIL", "key-123")

    [channel] = Settings(
        notification_channels=[_mailgun_channel()], postgres_dsn=_DSN
    ).notification_channels

    assert channel.mailgun is not None
    assert (
        channel.mailgun.messages_url
        == "https://api.mailgun.net/v3/mg.example.org/messages"
    )


def test_a_trailing_slash_on_the_api_base_url_is_ignored(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_MAILGUN_API_KEY_TRIAGE_MAIL", "key-123")

    [channel] = Settings(
        notification_channels=[
            _mailgun_channel(api_base_url="https://api.eu.mailgun.net/")
        ],
        postgres_dsn=_DSN,
    ).notification_channels

    assert channel.mailgun is not None
    assert (
        channel.mailgun.messages_url
        == "https://api.eu.mailgun.net/v3/mg.example.org/messages"
    )


def test_a_mailgun_channel_without_its_api_key_refuses_to_boot(monkeypatch):
    monkeypatch.delenv("NOTIFICATION_MAILGUN_API_KEY_TRIAGE_MAIL", raising=False)
    settings = Settings(notification_channels=[_mailgun_channel()], postgres_dsn=_DSN)
    with pytest.raises(ValueError, match="NOTIFICATION_MAILGUN_API_KEY_TRIAGE_MAIL"):
        settings.validate_server_settings()
    [channel] = settings.notification_channels
    with pytest.raises(ValueError, match="NOTIFICATION_MAILGUN_API_KEY_TRIAGE_MAIL"):
        _ = channel.api_key


def test_a_mailgun_channel_without_its_settings_refuses_to_boot(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_MAILGUN_API_KEY_TRIAGE_MAIL", "key-123")
    with pytest.raises(ValueError, match="mailgun"):
        Settings(notification_channels=[{"name": "triage-mail", "type": "mailgun"}])


def test_a_webhook_channel_with_mailgun_settings_refuses_to_boot(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL_OPS", _SLACK_WEBHOOK)
    with pytest.raises(ValueError, match="mailgun"):
        Settings(
            notification_channels=[
                {"name": "ops", "type": "slack", "mailgun": _MAILGUN}
            ]
        )


@pytest.mark.parametrize(
    ("mailgun", "fragment"),
    [
        ({"api_base_url": "http://api.mailgun.net"}, "https"),
        ({"domain": "mg.example.org/../v4"}, "domain"),
        ({"domain": ""}, "domain"),
        ({"to": []}, "to"),
        ({"to": ["ops@example.org\r\nBcc: victim@example.org"]}, "to"),
        ({"from": "AF <noreply@mg.example.org>\nBcc: victim@example.org"}, "from"),
        ({"from": ""}, "from"),
        ({"region": "eu"}, "region"),
    ],
    ids=[
        "http-base-url",
        "path-in-domain",
        "empty-domain",
        "no-recipients",
        "newline-in-to",
        "newline-in-from",
        "empty-from",
        "unknown-key",
    ],
)
def test_bad_mailgun_settings_refuse_to_boot(monkeypatch, mailgun, fragment):
    monkeypatch.setenv("NOTIFICATION_MAILGUN_API_KEY_TRIAGE_MAIL", "key-123")
    with pytest.raises(ValueError, match=fragment):
        Settings(notification_channels=[_mailgun_channel(**mailgun)])


def test_a_mailgun_channel_never_shows_its_api_key(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_MAILGUN_API_KEY_TRIAGE_MAIL", "key-secret-123")

    settings = Settings(notification_channels=[_mailgun_channel()], postgres_dsn=_DSN)

    assert "key-secret-123" not in repr(settings.notification_channels)
    assert "key-secret-123" not in json.dumps(settings.model_dump(mode="json"))


def test_trusted_proxy_ips_default_trusts_every_source() -> None:
    """The chart's NetworkPolicy, not this setting, limits who reaches the
    broker port by default; the ingress controller's pod address is not
    known ahead of time."""
    assert Settings().trusted_proxy_ips == ["*"]


def test_trusted_proxy_ips_parses_a_comma_list(monkeypatch) -> None:
    monkeypatch.setenv("TRUSTED_PROXY_IPS", " 10.42.0.0/16, 127.0.0.1 ,fd00::/8")
    assert Settings().trusted_proxy_ips == ["10.42.0.0/16", "127.0.0.1", "fd00::/8"]


@pytest.mark.parametrize(
    "value", ["ingress-nginx", "10.0.0.0/33", "10.0.0.1/8", "*,10.0.0.1", ""]
)
def test_trusted_proxy_ips_refuses_anything_but_addresses_or_a_lone_star(
    monkeypatch, value: str
) -> None:
    monkeypatch.setenv("TRUSTED_PROXY_IPS", value)
    with pytest.raises(ValueError, match="TRUSTED_PROXY_IPS"):
        Settings()


# ---------------------------------------------------------------------------
# FastAPI's interactive docs and schema routes (issue #765)
# ---------------------------------------------------------------------------


def test_api_docs_routes_are_off_by_default(monkeypatch):
    monkeypatch.delenv("EXPOSE_API_DOCS", raising=False)
    settings = Settings()

    assert settings.expose_api_docs is False
    assert settings.api_docs_routes == {
        "docs_url": None,
        "redoc_url": None,
        "openapi_url": None,
    }


def test_api_docs_routes_are_served_when_exposed(monkeypatch):
    monkeypatch.setenv("EXPOSE_API_DOCS", "true")
    settings = Settings()

    assert settings.expose_api_docs is True
    assert settings.api_docs_routes == {
        "docs_url": "/docs",
        "redoc_url": "/redoc",
        "openapi_url": "/openapi.json",
    }
