from __future__ import annotations

import ipaddress
import os
import re
from functools import lru_cache
from typing import Annotated, Any, Literal, TypedDict, assert_never

import structlog
from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode

from af_mcp_broker.constants import (
    BUILTIN_SERVICE_NAME,
    POOL_MIN_SIZE,
    SERVICE_LIST_FAILURE_TTL_SECONDS,
)
from af_mcp_broker.vault_config import VaultConfig

log = structlog.get_logger(__name__)

# Who a user-facing "Contact ..." message names when the deployment sets no
# support contact (Settings.support_contact). The portal words it the same
# way (portal/src/lib/supportContact.ts).
SUPPORT_CONTACT_FALLBACK = "your facility's administrators"

# A support_url: an https:// URL or a mailto: address, with no whitespace.
_SUPPORT_URL = re.compile(r"(https://|mailto:)\S+")

# Environment variables the broker refuses to boot with (see
# Settings._refuse_removed_env_vars), each with what to do instead.
_REMOVED_ENV_VARS = {
    # Admin access is the ``admin`` permission, granted in policy.yaml's
    # ``group_permissions`` like any other.
    "ADMIN_GROUP": (
        "ADMIN_GROUP (chart value broker.adminGroup) was removed: grant "
        "the admin permission to that group in policy.yaml's "
        "group_permissions instead, then unset ADMIN_GROUP."
    ),
    # The display name is platform-wide, no longer the admin search's own.
    "ADMIN_USER_DISPLAY_NAME_ATTRIBUTES": (
        "ADMIN_USER_DISPLAY_NAME_ATTRIBUTES (chart value "
        "broker.admin.userDisplayName.attributes) was renamed: set "
        "DISPLAY_NAME_ATTRIBUTES (chart value broker.displayNameAttributes) "
        "instead, then unset ADMIN_USER_DISPLAY_NAME_ATTRIBUTES."
    ),
    # One platform database: every feature that keeps state in Postgres
    # reads POSTGRES_DSN.
    **{
        name: (
            f"{name} (chart value {chart_value}) was replaced by the platform's "
            "one database setting: set POSTGRES_DSN (chart value "
            "broker.postgres.existingSecret) instead, then unset "
            f"{name}."
        )
        for name, chart_value in (
            ("USAGE_POSTGRES_DSN", "broker.usage.postgres.existingSecret"),
            (
                "MAINTENANCE_MODE_POSTGRES_DSN",
                "broker.maintenanceMode.postgres.existingSecret",
            ),
            ("FEEDBACK_POSTGRES_DSN", "broker.feedback.postgres.existingSecret"),
        )
    },
    # The retention rollup is a CronJob (af-mcp-broker usage rollup), not a
    # loop in every replica.
    "USAGE_ROLLUP_INTERVAL_SECONDS": (
        "USAGE_ROLLUP_INTERVAL_SECONDS (chart value "
        "broker.usage.rollupIntervalSeconds) was removed: the retention "
        "rollup runs as the usage-rollup CronJob, on the cron schedule "
        "broker.usage.rollupSchedule. Unset USAGE_ROLLUP_INTERVAL_SECONDS."
    ),
}

# ---------------------------------------------------------------------------
# Identity provider config (issue #66 PR4) — one entry per identity provider
# the broker can link a user's account to. Unifies the two linking
# mechanisms (Keycloak's stored-broker-token pattern and the broker acting
# as a direct OAuth 2.1 client) into a single discriminated-union list.
# `alias` doubles as the portal-facing id on GET /v1/identities — no
# separate id-to-alias mapping.
# ---------------------------------------------------------------------------

# An alias becomes a Vault KV path segment and, for oauth21-direct, part of
# the OAUTH21_CLIENT_SECRET_<ALIAS> env var name, so it is held to lowercase
# alphanumeric words joined by single "-" or by single "_", never both in one
# alias. charts/af-mcp-platform/values.schema.json carries the same pattern
# for broker.identityProviders[].alias.
IDENTITY_PROVIDER_ALIAS_PATTERN = r"^([a-z0-9]+(-[a-z0-9]+)*|[a-z0-9]+(_[a-z0-9]+)*)$"
IdentityProviderAlias = Annotated[str, Field(pattern=IDENTITY_PROVIDER_ALIAS_PATTERN)]


class KeycloakBrokeredProviderConfig(BaseModel):
    """A Keycloak IdP the broker retrieves a stored brokered token from (``OIDCProvider`` — see ``GET /realms/<realm>/broker/<alias>/token``).

    ``alias`` must match the IdP alias configured in the OIDC issuer's realm.
    """

    type: Literal["keycloak-brokered"] = "keycloak-brokered"
    alias: IdentityProviderAlias
    targets: list[str] = Field(default_factory=list)

    # Portal-facing metadata for GET /v1/identities. Optional so a minimal
    # provider config still parses; an operator who leaves these blank just
    # gets an empty label/description on the Identities page until they fill
    # them in.
    display_name: str = ""
    enables: str = ""


# The events a feature may name in its notify settings; feedback is the first
# (and so far only) feature that notifies.
FEEDBACK_NOTIFY_EVENTS = frozenset({"submitted"})

# slack and mattermost accept a JSON body {"text": ...} on a secret webhook
# URL, Slack also {"blocks": [...]}; mailgun sends an email through
# Mailgun's HTTP API. Each type has its own formatter
# (notifications/formatting.py).
NotificationChannelType = Literal["slack", "mattermost", "mailgun"]

# Mailgun serves a sending domain only from the region it was created in:
# https://api.mailgun.net for the US region, https://api.eu.mailgun.net for
# the EU region.
# https://documentation.mailgun.com/docs/mailgun/api-reference/api-overview
MAILGUN_US_API_BASE_URL = "https://api.mailgun.net"
# A DNS name: the domain becomes a path segment of the API URL, so it must not
# carry "/" or "..".
_DNS_NAME = r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$"


def _notification_channel_invalid(name: str, reason: str) -> ValueError:
    """Log why notification channel *name* refuses to boot, and return the error to raise."""
    log.error("config.notification_channel_invalid", reason=reason, channel=name)
    return ValueError(f"Notification channel {name!r}: {reason}.")


class MailgunChannelConfig(BaseModel):
    """Where a ``mailgun`` channel sends mail (issue #606): the sending domain, its region's API, and the From and To addresses.

    These are operator configuration, not credentials; the API key is read
    from the environment (``NotificationChannelConfig.api_key_env_var``).
    ``from`` and ``to`` become mail headers, so a line break in either, which
    would start another header, refuses to boot.
    """

    model_config = ConfigDict(extra="forbid")

    domain: str = Field(pattern=_DNS_NAME)
    api_base_url: str = MAILGUN_US_API_BASE_URL
    sender: str = Field(alias="from", min_length=1)
    recipients: list[Annotated[str, Field(min_length=1)]] = Field(
        alias="to", min_length=1
    )

    @field_validator("api_base_url")
    @classmethod
    def _https_base_url(cls, value: str) -> str:
        if not value.startswith("https://"):
            raise ValueError("api_base_url must be an https URL")
        return value.rstrip("/")

    @field_validator("sender", "recipients")
    @classmethod
    def _one_header_line(cls, value: str | list[str]) -> str | list[str]:
        for address in [value] if isinstance(value, str) else value:
            if not address.isprintable():
                raise ValueError("an address must be one line of printable characters")
        return value

    @property
    def messages_url(self) -> str:
        """Mailgun's send endpoint for this domain: ``<api_base_url>/v3/<domain>/messages``."""
        return f"{self.api_base_url}/v3/{self.domain}/messages"


class NotificationChannelConfig(BaseModel):
    """One named notification channel from ``NOTIFICATION_CHANNELS`` (issue #587).

    Channels are a platform setting: an operator defines them once, and a
    feature names the ones it sends to. A channel's credential is never part
    of this JSON: a ``slack`` or ``mattermost`` channel's webhook URL is read
    from ``webhook_env_var`` and a ``mailgun`` channel's API key from
    ``api_key_env_var``, which the chart fills from Secrets. Loading fails
    when the ``mailgun`` settings are missing from a ``mailgun`` channel or
    given to another type. The credential is read where it is used, so a job
    that only enqueues messages (the daily report) runs without it; the
    server, which delivers them, refuses to start when it is missing or a
    webhook URL is not https (``Settings.validate_server_settings``).
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")
    type: NotificationChannelType
    mailgun: MailgunChannelConfig | None = None

    def _env_var(self, prefix: str) -> str:
        return prefix + self.name.replace("-", "_").upper()

    @property
    def webhook_env_var(self) -> str:
        """Environment variable holding this channel's webhook URL: ``NOTIFICATION_WEBHOOK_URL_<NAME>``, the name uppercased with ``-`` replaced by ``_``."""
        return self._env_var("NOTIFICATION_WEBHOOK_URL_")

    @property
    def api_key_env_var(self) -> str:
        """Environment variable holding a ``mailgun`` channel's API key: ``NOTIFICATION_MAILGUN_API_KEY_<NAME>``, named as ``webhook_env_var`` is."""
        return self._env_var("NOTIFICATION_MAILGUN_API_KEY_")

    @property
    def webhook_url(self) -> SecretStr:
        """The incoming-webhook URL, read from ``webhook_env_var``; a credential, never logged. Raises when it is unset or not https."""
        url = os.environ.get(self.webhook_env_var, "")
        if not url.startswith("https://"):
            reason = "unset or empty" if not url else "not an https URL"
            raise _notification_channel_invalid(
                self.name,
                f"{self.webhook_env_var} is {reason}; it must be the channel's "
                "https webhook URL",
            )
        return SecretStr(url)

    @property
    def api_key(self) -> SecretStr:
        """A ``mailgun`` channel's API key, read from ``api_key_env_var``; a credential, never logged. Raises when it is unset."""
        key = os.environ.get(self.api_key_env_var, "")
        if not key:
            raise _notification_channel_invalid(
                self.name, f"{self.api_key_env_var} is unset or empty"
            )
        return SecretStr(key)

    def require_credential(self) -> None:
        """Fail startup loudly when the channel's credential is missing or wrong, instead of at the first notification."""
        if self.type == "mailgun":
            self.api_key  # noqa: B018 -- read for its check
        else:
            self.webhook_url  # noqa: B018 -- read for its check

    @model_validator(mode="after")
    def _check_mailgun_settings(self) -> NotificationChannelConfig:
        """Fail loudly when a ``mailgun`` channel lacks its mailgun settings or another type is given them."""
        if self.type == "mailgun":
            if self.mailgun is None:
                raise _notification_channel_invalid(
                    self.name, "a mailgun channel needs its mailgun settings"
                )
            return self
        if self.mailgun is not None:
            raise _notification_channel_invalid(
                self.name,
                f"mailgun settings are only for a mailgun channel, not {self.type}",
            )
        return self


class OAuth21DirectProviderConfig(BaseModel):
    """A backend OAuth 2.1 authorization server the broker acts as a direct client to (``OAuth21Provider``) — see docs/auth.md for why this differs from the Keycloak-brokered path above."""

    type: Literal["oauth21-direct"] = "oauth21-direct"
    alias: IdentityProviderAlias
    targets: list[str] = Field(default_factory=list)
    authorization_endpoint: AnyHttpUrl
    token_endpoint: AnyHttpUrl
    issuer: str
    scope: str = "openid profile email"

    # RFC 7009 token revocation endpoint. Optional -- when unset,
    # OAuth21Provider.revoke() skips the upstream call entirely and only
    # deletes the locally-stored token (see docs/auth.md and issue #86).
    revocation_endpoint: AnyHttpUrl | None = None

    # The client_id this backend AS registered the broker under. None means
    # the AS identifies the broker by its shared CIMD URL
    # (Settings.oauth21_client_id) instead -- the right choice for an AS that
    # supports CIMD; an AS with a static client registry (e.g. JupyterHub's
    # services) needs its own id here.
    client_id: str | None = None

    # True when the backend AS registered `client_id` as a confidential
    # client: the broker then authenticates every token-endpoint and
    # revocation call with client_secret_post. The secret itself is never part
    # of this config (IDENTITY_PROVIDERS is a plain env value) -- it is read
    # from the `client_secret_env_var` environment variable where it is used,
    # and the server refuses to start when it is missing
    # (Settings.validate_server_settings).
    confidential: bool = False

    # Portal-facing metadata for GET /v1/identities. Optional so a minimal
    # provider config still parses; an operator who leaves these blank just
    # gets an empty label/description on the Identities page until they fill
    # them in.
    display_name: str = ""
    enables: str = ""

    @property
    def client_secret_env_var(self) -> str:
        """Environment variable holding this provider's client secret: ``OAUTH21_CLIENT_SECRET_<ALIAS>``, with the alias uppercased and every non-alphanumeric character replaced by ``_`` (aliases may contain ``-``, env var names may not)."""
        return (
            "OAUTH21_CLIENT_SECRET_" + re.sub(r"[^A-Za-z0-9]", "_", self.alias).upper()
        )

    @property
    def client_secret(self) -> SecretStr | None:
        """The confidential client secret, read from ``client_secret_env_var``, or None for a public client.

        Raises when a confidential provider's secret is unset or empty -- the
        backend AS would otherwise reject the first token exchange.
        """
        if not self.confidential:
            return None
        secret = os.environ.get(self.client_secret_env_var, "")
        if not secret:
            log.error(
                "config.oauth21_invalid",
                alias=self.alias,
                reason=f"{self.client_secret_env_var} is unset or empty",
            )
            raise ValueError(
                f"{self.client_secret_env_var} must be set when oauth21-direct "
                f"provider {self.alias!r} sets confidential: true -- it is the "
                "client secret the broker authenticates to the backend AS with."
            )
        return SecretStr(secret)

    @model_validator(mode="after")
    def _check_client_id(self) -> OAuth21DirectProviderConfig:
        """Fail loudly when a confidential provider is missing its own ``client_id``: a client secret only makes sense for a client the backend AS registered."""
        if not self.confidential:
            return self
        if self.client_id is None:
            log.error(
                "config.oauth21_invalid",
                alias=self.alias,
                reason="confidential is true but client_id is unset",
            )
            raise ValueError(
                f"oauth21-direct provider {self.alias!r} sets confidential: "
                "true but no client_id -- a client secret only makes sense "
                "for a client_id the backend AS registered for the broker."
            )
        return self


class BrokerIssuedProviderConfig(BaseModel):
    """An AF-native credential source: the broker itself signs short-TTL identity-assertion JWTs (``BrokerIssuedProvider``, issue #162) — no linking, no external identity system, the broker is authoritative. See docs/auth.md's "Federated and facility-native backends" section.

    Carries no per-target token options: the ``aud`` and POSIX requirement of
    each target's token are declared on the *service* (``ServiceSpec.audience``
    / ``requires_posix``, issue #257) and resolved from the registry at wiring
    time, so every token property of a service lives in one place -- the
    service entry -- rather than being split between here and the aggregator.
    """

    type: Literal["broker-issued"] = "broker-issued"
    alias: IdentityProviderAlias
    targets: list[str] = Field(default_factory=list)

    # Portal-facing metadata for GET /v1/identities. Optional so a minimal
    # provider config still parses; an operator who leaves these blank just
    # gets an empty label/description on the Identities page until they fill
    # them in.
    display_name: str = ""
    enables: str = ""


class CondorTokenProviderConfig(BaseModel):
    """An AF-native credential source for HTCondor IDTOKENs (``CondorTokenProvider``, issue #169): the broker mints an AF Broker Identity Token with ``aud=audience`` plus POSIX claims and exchanges it at condor-token-service's ``POST /v1/token`` — see docs/auth.md's "CondorTokenProvider" section.

    ``service_url`` is the base URL of the condor-token-service deployment
    (no path — the provider appends ``/v1/token``). ``audience`` is the exact
    ``aud`` claim the service verifies; the default matches the service's own
    default and should only change if a deployment renames itself.
    """

    type: Literal["condor-token"] = "condor-token"
    alias: IdentityProviderAlias
    targets: list[str] = Field(default_factory=list)
    service_url: AnyHttpUrl
    audience: str = "condor-token-service"

    # Portal-facing metadata for GET /v1/identities. Optional so a minimal
    # provider config still parses; an operator who leaves these blank just
    # gets an empty label/description on the Identities page until they fill
    # them in.
    display_name: str = ""
    enables: str = ""


class KrbTokenProviderConfig(BaseModel):
    """An AF-native credential source for CERN Kerberos tickets (``KrbTokenProvider``, issue #274): the broker mints an AF Broker Identity Token with ``aud=audience`` and exchanges it, together with a caller-supplied CERN username/password, at krb5-token-service's ``POST /v1/mint`` — see docs/auth.md's "KrbTokenProvider" section.

    Unlike ``CondorTokenProviderConfig``, the broker holds no standing
    secret for this exchange: the CERN password is a live, non-recoverable
    secret supplied per-call via ``POST /v1/krb5/ticket`` (mirroring x509's
    passphrase-unlock flow) and is never persisted.

    ``service_url`` is the base URL of the krb5-token-service deployment
    (no path — the client appends ``/v1/mint``). ``audience`` is the
    exact ``aud`` claim the service verifies; the default matches the
    service's own default and should only change if a deployment renames
    itself.
    """

    type: Literal["krb5-token"] = "krb5-token"
    alias: IdentityProviderAlias
    targets: list[str] = Field(default_factory=list)
    service_url: AnyHttpUrl
    audience: str = "krb5-token-service"

    # Portal-facing metadata for GET /v1/identities. Optional so a minimal
    # provider config still parses; an operator who leaves these blank just
    # gets an empty label/description on the Identities page until they fill
    # them in.
    display_name: str = ""
    enables: str = ""


class X509ProviderConfig(BaseModel):
    """A grid-certificate credential source (``X509Provider``): VOMS proxies minted for the entry's targets, delivered by service-side redemption (``POST /v1/credentials/x509/redeem``) rather than header injection — see docs/auth.md.

    ``service_url`` is the base URL of the voms-token-service deployment
    (no path — the client appends ``/v1/mint``); proxies and the Globus
    passphrase persist in Vault (the connection settings are therefore
    required — see ``_validate_vault_config``). ``voms``/``valid`` are the
    VOMS attribute set and proxy validity (HH:MM) forwarded on every mint;
    ``audience`` is
    the ``aud`` claim minted into each mint call's AF Broker Identity Token
    (same shape as ``CondorTokenProviderConfig``). Multiple entries with
    different service URLs/VOs are expressible — every ``auth_type: x509``
    service must be covered by an explicit entry (see
    ``wiring/checks.py``'s ``validate_x509_provider_targets``); there is no
    synthesized fallback.
    """

    type: Literal["x509"] = "x509"
    alias: IdentityProviderAlias
    targets: list[str] = Field(default_factory=list)
    service_url: AnyHttpUrl
    voms: str
    valid: str = "192:00"
    audience: str = "voms-token-service"

    # Portal-facing metadata for GET /v1/identities. Optional so a minimal
    # provider config still parses; an operator who leaves these blank just
    # gets an empty label/description on the Identities page until they fill
    # them in.
    display_name: str = ""
    enables: str = ""


class ServiceXTokenProviderConfig(BaseModel):
    """An AF-native credential source for ServiceX access tokens (``ServiceXProvider``, issue #295): the broker mints an AF Broker Identity Token with ``aud=audience`` and exchanges it, together with the caller's Vault-stored ServiceX personal refresh token, at servicex-token-service's ``POST /v1/redeem`` — see docs/auth.md's "ServiceXProvider" section.

    Unlike ``KrbTokenProviderConfig``, the refresh token is a standing
    secret: it is captured once via ``POST /v1/servicex/link`` and persisted
    in Vault (mirroring ``X509ProviderConfig``),
    enabling hands-free access-token redemption on every subsequent call —
    there is no oauth21-direct authorization server to redirect through
    (ServiceX has none; see the issue for why ``oauth21-direct`` does not
    apply here).

    ``service_url`` is the base URL of the servicex-token-service deployment
    (no path — the client appends ``/v1/redeem``). ``audience`` is the exact
    ``aud`` claim the service verifies; the default matches the service's
    own default and should only change if a deployment renames itself.
    """

    type: Literal["servicex-token"] = "servicex-token"
    alias: IdentityProviderAlias
    targets: list[str] = Field(default_factory=list)
    service_url: AnyHttpUrl
    audience: str = "servicex-token-service"

    # Portal-facing metadata for GET /v1/identities. Optional so a minimal
    # provider config still parses; an operator who leaves these blank just
    # gets an empty label/description on the Identities page until they fill
    # them in.
    display_name: str = ""
    enables: str = ""

    # Where the portal's ServiceXIdentityCard links out to for the user to
    # obtain/copy their personal ServiceX refresh token (e.g.
    # "https://servicex.example.org/api-token"). The broker has no
    # ServiceX-specific route knowledge -- this is an opaque, operator-
    # configured URL. None hides the "Get your ServiceX token" button.
    external_login_url: AnyHttpUrl | None = None


# Credential kinds the HTCondor credmon integration can serve -- each has a
# redeem endpoint (POST /v1/credentials/<kind>/redeem) -- see docs/credmon.md.
CredmonKindName = Literal["x509", "krb5", "servicex"]
_DEFAULT_CREDMON_KINDS: tuple[CredmonKindName, ...] = ("x509", "krb5", "servicex")


IdentityProviderConfig = Annotated[
    KeycloakBrokeredProviderConfig
    | OAuth21DirectProviderConfig
    | BrokerIssuedProviderConfig
    | CondorTokenProviderConfig
    | KrbTokenProviderConfig
    | X509ProviderConfig
    | ServiceXTokenProviderConfig,
    Field(discriminator="type"),
]


# ---------------------------------------------------------------------------
# Typed sub-configs. ``Settings`` keeps the flat, env-var-shaped fields (the
# operator interface); each model below groups the settings of one feature
# and can only be built when they are all present, so code that receives one
# needs no runtime narrowing. ``Settings`` exposes them as properties that
# are built from the flat fields at read time.
# ---------------------------------------------------------------------------

# A non-empty secret DSN: an unset or blank DSN is not a usable connection.
PostgresDsn = Annotated[SecretStr, Field(min_length=1)]


class VaultKvPaths(BaseModel):
    """The KV-v2 path prefix of every Vault-backed store, derived from one root.

    Each store keeps its records under ``{root}/<fixed suffix>``, so the stores
    of one release never collide and a Vault policy grants a release exactly its
    ``{root}/*`` subtree. Two releases sharing a KV mount need different roots.
    """

    model_config = ConfigDict(frozen=True)

    root: str

    @field_validator("root")
    @classmethod
    def _strip_and_require(cls, root: str) -> str:
        root = root.strip("/")
        if not root:
            raise ValueError("the Vault KV root must not be empty")
        return root

    @property
    def tokens(self) -> str:
        """OAuth 2.1 token store: ``{prefix}/{subject}/{alias}``."""
        return f"{self.root}/tokens"

    @property
    def token_registry(self) -> str:
        """Token registry (manually minted bearer tokens and PATs)."""
        return f"{self.root}/token-registry"

    @property
    def client_authorizations(self) -> str:
        """Stored MCP client approvals: ``{prefix}/by-principal/{subject}``."""
        return f"{self.root}/client-authorizations"

    @property
    def principal_cache(self) -> str:
        """Persisted principal cache: ``{prefix}/{principal_id}``."""
        return f"{self.root}/principal-cache"

    @property
    def maintenance_mode(self) -> str:
        """The maintenance-mode record."""
        return f"{self.root}/maintenance-mode"

    @property
    def x509(self) -> str:
        """Per-subject x509 link/proxy records: ``{prefix}/{subject}/x509``."""
        return f"{self.root}/x509"

    @property
    def krb5(self) -> str:
        """Per-subject krb5 link/ticket records: ``{prefix}/{subject}/krb5``."""
        return f"{self.root}/krb5"

    @property
    def servicex(self) -> str:
        """Per-subject ServiceX link/token records: ``{prefix}/{subject}/servicex``."""
        return f"{self.root}/servicex"

    @property
    def credmon_state(self) -> str:
        """Credmon sync lease and status records."""
        return f"{self.root}/credmon"

    @property
    def offboarding(self) -> str:
        """The offboarding sweep's gone-since record: ``{prefix}/gone-since``."""
        return f"{self.root}/offboarding"


class CredmonApiConfig(BaseModel):
    """Where the credmon storer stores top tokens: the htcondor-api service, its token file and the user domain."""

    model_config = ConfigDict(frozen=True)

    url: AnyHttpUrl
    token_file: str = Field(min_length=1)
    user_domain: str = Field(min_length=1)
    # The storer enumerates linked users from the Vault-backed identity stores
    # and coordinates replicas through a Vault lease.
    vault: VaultConfig


class InMemoryUsageStoreConfig(BaseModel):
    """Usage records are kept in process memory."""

    model_config = ConfigDict(frozen=True)


class PostgresConfig(BaseModel):
    """The platform database every Postgres-backed feature shares, and the size of the process's one connection pool to it."""

    model_config = ConfigDict(frozen=True)

    dsn: PostgresDsn
    pool_max_size: int = Field(ge=POOL_MIN_SIZE)


class PostgresUsageStoreConfig(BaseModel):
    """Usage records are kept in Postgres (the platform database, ``Settings.postgres``)."""

    model_config = ConfigDict(frozen=True)


UsageStoreConfig = InMemoryUsageStoreConfig | PostgresUsageStoreConfig


class InMemoryMaintenanceStoreConfig(BaseModel):
    """The maintenance-mode flag is kept in process memory."""

    model_config = ConfigDict(frozen=True)


class InMemoryBackendConfig(BaseModel):
    """The state is kept in process memory."""

    model_config = ConfigDict(frozen=True)


class VaultBackendConfig(BaseModel):
    """The state is kept in Vault."""

    model_config = ConfigDict(frozen=True)

    vault: VaultConfig


# The persistence choice of a store that is in memory or in Vault: the OAuth
# 2.1 token store, the token registry and the principal cache.
VaultSelectableBackendConfig = InMemoryBackendConfig | VaultBackendConfig


class VaultMaintenanceStoreConfig(BaseModel):
    """The maintenance-mode flag is kept in Vault."""

    model_config = ConfigDict(frozen=True)

    vault: VaultConfig


class PostgresMaintenanceStoreConfig(BaseModel):
    """The maintenance-mode flag is kept in Postgres (the platform database, ``Settings.postgres``)."""

    model_config = ConfigDict(frozen=True)


MaintenanceStoreConfig = (
    InMemoryMaintenanceStoreConfig
    | VaultMaintenanceStoreConfig
    | PostgresMaintenanceStoreConfig
)


class ApiDocsRoutes(TypedDict):
    """The ``FastAPI`` arguments that register its docs and schema routes; ``None`` leaves a route unregistered."""

    docs_url: str | None
    redoc_url: str | None
    openapi_url: str | None


# pydantic-settings matches env vars to field names case-insensitively, so the
# uppercase env var names (OIDC_ISSUER, ...) map to these fields without
# explicit aliases.


class Settings(BaseSettings):
    # ``keycloak_dependency`` injects Settings via ``Depends(Settings)``. FastAPI
    # builds a request model from the callable's signature, and the pydantic-
    # settings ``BaseSettings.__init__`` exposes private (``_cli_parse_args`` …)
    # parameters that FastAPI cannot turn into fields. Overriding ``__init__``
    # with a plain ``**data`` signature keeps env loading intact while giving
    # FastAPI a clean signature to introspect.
    def __init__(self, **data: Any) -> None:
        super().__init__(**data)

    # OIDC configuration. The issuer is a fact about the deployer's own
    # Keycloak realm, so it has no default: an empty value is a boot error
    # (``wiring.identity.require_oidc_issuer``) rather than a silent fallback
    # to another facility's realm for JWT validation and JWKS fetches.
    oidc_issuer: str = ""
    oidc_audience: str = "mcp-gateway"
    # Optional realm URL for server-to-server (back-channel) Keycloak calls
    # -- JWKS, token endpoint, Admin REST API, brokered-token fetch. Set it
    # when the issuer is only reachable by its externally-advertised hostname
    # (it's embedded in tokens' `iss`) but the broker runs in the same
    # cluster and should reach Keycloak via cluster-local DNS instead of
    # hairpinning back out through the public ingress. Empty (the common
    # case) means back-channel calls use oidc_issuer directly.
    oidc_internal_url: str = ""

    # Policy and service config files read at startup
    policy_file: str = "/etc/af-mcp/policy.yaml"
    services_file: str = "/etc/af-mcp/services.yaml"

    # Name of the builtin gateway service the registry self-registers for the
    # broker's own af_* methods (issue #240) -- its registry key, catalog
    # identity, and audit/usage `mcp_service` label. Deployment-configurable so
    # a facility can align it with its service-naming convention; the reserved
    # `af` prefix (and the af_* method wire-names) are unaffected. Default is
    # constants.BUILTIN_SERVICE_NAME.
    builtin_service_name: str = BUILTIN_SERVICE_NAME

    # Groups that gate the whole platform (identity.require_platform_member):
    # a principal holding ANY listed group, compared case-insensitively and
    # exactly (a subgroup is not a member of its parent), may use /v1 and
    # /mcp; everyone else gets a 403 naming these groups. Empty (the default)
    # admits every authenticated principal. Entries use the spelling the
    # principal directory yields (see principal_directory_group_full_path).
    # Env form is a comma-separated list, like golang-htcondor's
    # HTTP_API_MCP_ACCESS_GROUP: whitespace is trimmed and empty entries are
    # dropped. NoDecode keeps pydantic-settings from demanding JSON for the
    # env value.
    access_groups: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # Keycloak user fields joined with spaces into the name the platform shows
    # for a person: af_whoami, the admin user search and the maintenance
    # status, and the feedback triage views. Each entry is a top-level user
    # field (`username`, `email`, `firstName`, `lastName`) or, failing that,
    # a custom user attribute, such as the POSIX unix name attribute
    # posix_unixname_attribute names. A user with none of them set is shown
    # by username. Display only: records and logs keep the subject.
    # Env form is a comma-separated list, like access_groups.
    display_name_attributes: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["firstName", "lastName"]
    )

    # The facility's support contact, named by every user-facing message that
    # tells the user to contact someone (support_contact). support_url is an
    # https:// URL or a mailto: address. Both empty by default.
    support_name: str = ""
    support_url: str = ""

    # Audit log destination; "-" means stdout
    audit_log_file: str = "-"

    # tiktoken encoding name used to ESTIMATE how many tokens a tool
    # result's text (text blocks, structured content, text resources) would
    # occupy if injected into an LLM client's context
    # (AuditRecord.result_tokens_est -- see
    # audit/measure.py). It is an estimate of context-injection size, not a
    # provider-reported count: different LLMs tokenize differently, and
    # o200k_base is simply a reasonable modern reference tokenizer. Empty
    # string disables token estimation entirely, images included (the field
    # stays None; byte measurement is unaffected).
    token_estimate_encoding: str = "o200k_base"  # noqa: S105 -- tiktoken encoding name, not a secret

    # Which MeteringBackend implementation (metering.py) carries
    # success/error audit records from the tool-call hot path to the worker
    # that measures and writes them. "in_process" is the queue + background
    # worker; "inline" measures and writes in the tool call itself (unit
    # tests, local dev). The Literal is deliberately closed: the extension
    # point exists (a future distributed backend, e.g. taskiq, widens this
    # Literal alongside its implementation), but a value must never be
    # accepted before its implementation exists -- fail-closed at Settings
    # construction time.
    metering_backend: Literal["in_process", "inline"] = "in_process"

    # Which UsageStore implementation (usage/) accumulates per-user tool-call
    # usage -- the per-(day, service, tool, outcome) aggregates GET /v1/usage
    # serves. "in_memory" is single-replica and lost on restart (fine for dev
    # and small facilities that treat usage as a convenience view; the audit
    # log stays authoritative either way); "postgres" persists events to the
    # af_mcp_usage_events table via asyncpg -- see usage/postgres.py.
    usage_store_backend: Literal["in_memory", "postgres"] = "in_memory"

    # asyncpg-compatible DSN (postgresql://user:pass@host/db) of the
    # platform's one Postgres database, shared by every feature that keeps
    # state there: the postgres usage store, the postgres maintenance-mode
    # store, the feedback inbox, the notification outbox and the daily
    # report. Their tables belong together (a feedback report and its
    # notification are written in one transaction), so they are never split
    # across databases. Required when any of them is selected -- fail-closed
    # at Settings construction time, see _validate_postgres_config. With
    # Crunchy PGO this is typically the `uri` key of the operator-generated
    # `<cluster>-pguser-<user>` secret, wired in the chart via
    # broker.postgres.existingSecret.
    postgres_dsn: SecretStr | None = None
    # Every feature above shares one asyncpg connection pool per process (a
    # broker replica or a job pod), which opens at most this many
    # connections; Postgres max_connections is sized from it. At least
    # POOL_MIN_SIZE, the connections the pool opens at start.
    postgres_pool_max_size: int = Field(default=10, ge=POOL_MIN_SIZE)

    # The metering worker (metering.py) buffers usage records and hands
    # them to the usage store as one batch -- one round trip instead of one per
    # tool call -- once usage_batch_max records have accumulated or
    # usage_batch_interval_ms have elapsed since the first buffered record,
    # whichever comes first, and on shutdown. The audit line is always written
    # first, so up to one interval of buffered usage rows is lost on a hard
    # crash while the authoritative audit log stays complete.
    usage_batch_max: int = Field(default=100, ge=1)
    usage_batch_interval_ms: int = Field(default=1000, ge=1)

    # Postgres usage store only (the in_memory store already keeps aggregates,
    # not raw rows). Raw af_mcp_usage_events rows older than this many UTC
    # days are folded into the af_mcp_usage_daily rollup and deleted, bounding
    # the table; /v1/usage reads raw rows inside the window and the rollup
    # beyond it, so history is not lost -- only per-call detail (audit_id,
    # token_id, trace_id) ages out, and the audit log keeps that. 0 keeps raw
    # rows forever (the job refuses to run). The job is the usage-rollup
    # CronJob (af-mcp-broker usage rollup, usage/rollup.py), on the chart's
    # broker.usage.rollupSchedule.
    usage_retention_days: int = Field(default=365, ge=0)

    # Which MaintenanceModeStore implementation (maintenance/store.py) holds the
    # broker's maintenance-mode flag -- must be visible to every replica
    # consistently. Mirrors the in_memory/vault/postgres selection shape
    # used elsewhere in this file for token_registry_backend and others.
    # "in_memory" is the single-replica/local-dev default; a startup check
    # elsewhere warns (never fails) when it's selected alongside more than
    # one replica, since maintenance mode then won't propagate across pods.
    maintenance_mode_backend: Literal["in_memory", "vault", "postgres"] = "in_memory"

    # The feedback inbox (issue #587): the af_*_feedback gateway tools and
    # their store. Off by default. Reports must survive a restart, so the
    # feature has no in-memory store: when enabled it needs postgres_dsn.
    feedback_enabled: bool = False
    # A user may send one report per this many seconds, on /v1 and /mcp
    # together; 0 means no limit.
    feedback_submit_interval_seconds: int = Field(default=600, ge=0)
    # The notification channels (notification_channels) a new report is
    # announced on, and on which events; empty sends nothing. Env form is a
    # comma-separated list, like access_groups.
    feedback_notify_channels: Annotated[list[str], NoDecode] = Field(
        default_factory=list
    )
    feedback_notify_events: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["submitted"]
    )
    # Name the reporter (their display name) in the announcements. Off by
    # default: a name is personal data, and a chat is a third party.
    feedback_notify_include_reporter: bool = False

    # Named notification channels, defined once for the platform and named by
    # the features that notify (feedback_notify_channels,
    # report_daily_channels). JSON list of {"name", "type"}; each channel's
    # webhook URL is its own env var (see NotificationChannelConfig). Their
    # messages wait in the notification outbox in the platform database, so
    # defining one needs postgres_dsn.
    notification_channels: list[NotificationChannelConfig] = Field(default_factory=list)

    # The daily status report (issue #662), run by `af-mcp-broker report
    # daily` from a CronJob: the notification channels it is sent to (env
    # form is a comma-separated list, like access_groups), whether it names
    # the most active users (their display names: personal data, off by
    # default), and the gateway host its subject names. The report is written
    # to the notification outbox; its Feedback section is there only when
    # feedback_enabled.
    report_daily_channels: Annotated[list[str], NoDecode] = Field(default_factory=list)
    report_daily_include_users: bool = False
    report_gateway_host: str = ""

    # How long each replica caches the maintenance flag in-process before
    # re-reading the backing store (maintenance.CachingMaintenanceModeStore).
    # The flag is read on every non-admin request, so for the vault/postgres
    # backends this bounds store reads to ~one per TTL per replica. A toggle
    # made on another replica becomes visible here within this many seconds;
    # the replica that handled the toggle sees it at once. 0 disables the
    # cache. Not applied to in_memory, where a read is a field access.
    maintenance_mode_cache_ttl_seconds: float = Field(default=5.0, ge=0)

    # OTLP/HTTP collector base URL (e.g. http://collector:4318): TRANSPORT
    # only, shared by every OTel signal (traces, metrics, usage events). It
    # turns nothing on by itself; each signal has its own switch, and an
    # enabled signal with no endpoint is a startup error
    # (_validate_otlp_endpoint). The field name is deliberately the standard
    # OTel env var OTEL_EXPORTER_OTLP_ENDPOINT (pydantic-settings matches it
    # case-insensitively), which the SDK's OTLP exporters also read natively
    # (appending each signal's /v1/<signal> path) -- the broker only checks it
    # is present and lets the exporters do their own env handling (headers,
    # TLS and timeouts included).
    otel_exporter_otlp_endpoint: str = ""

    # Turns on OTel trace EMISSION (tracing.py). Off by default: no SDK tracer
    # provider is installed and every OTel API call -- fastmcp's native spans
    # included -- no-ops. Sampling is configured through the standard
    # OTEL_TRACES_SAMPLER / OTEL_TRACES_SAMPLER_ARG env vars, which the SDK
    # reads natively; the default sampler (parentbased_always_on) is fine at
    # tool-call volumes.
    tracing_enabled: bool = False

    # Turns on OTel aggregate-metrics EMISSION over OTLP (otel_metrics.py):
    # calls, errors, duration and result-size sums by service, method,
    # action_type and outcome -- never per-user. Off by default, and then
    # nothing is installed. The collector, headers and TLS come from the
    # standard OTEL_EXPORTER_OTLP_* variables the SDK exporter reads natively,
    # shared with tracing. Independent of the Prometheus port.
    otel_metrics_enabled: bool = False

    # Emit every tool call's usage record as an OTel LOG record over OTLP
    # (usage/otel_events.py), beside the usage store, which stays
    # authoritative. Unlike metrics these carry subject and token_id,
    # so the receiving log backend needs its own access control. Off by
    # default, and then the store is not wrapped. Collector, headers and TLS
    # come from the standard OTEL_EXPORTER_OTLP_* variables, shared with
    # tracing and metrics.
    usage_events_otlp_enabled: bool = False

    # Prometheus /metrics is served on its own port so a NetworkPolicy can
    # firewall scraping separately from API traffic. 0 picks an ephemeral
    # port (tests); a negative value disables the metrics server.
    metrics_port: int = 9090

    # FastAPI's interactive docs and schema (/docs, /redoc, /openapi.json) on
    # the API port. Off by default: the full API schema is of no use to a
    # deployment's callers. The local development task (`pixi run broker`)
    # turns them on.
    expose_api_docs: bool = False

    # Peers whose X-Forwarded-Proto/X-Forwarded-For the broker believes
    # (uvicorn's ProxyHeadersMiddleware, app.py): addresses or CIDRs, or a
    # lone "*" for every peer. The forwarded scheme is load-bearing: the
    # self-referential URLs the broker serves (/.well-known/cimd's client_id,
    # the RFC 9728 `resource`, the OAuth 2.1 link URL) must carry the
    # client-visible https. "*" is the default because the ingress
    # controller's pod address is not known ahead of time; the chart's
    # NetworkPolicy limits who reaches the API port. A deployment that knows
    # its proxies' pod CIDR narrows it here.
    trusted_proxy_ips: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["*"]
    )

    # User-facing portal, used in unlock hints and identity-linking redirects.
    # No default: the portal hostname is the deployer's own (PORTAL_URL).
    # Left empty, hints and redirects carry host-relative portal paths.
    portal_url: str = ""

    # /mcp aggregator transport mode (issue #128). Streamable-HTTP sessions
    # are in-process state: a stateful session (the fastmcp/mcp SDK default)
    # created by one pod's `initialize` only exists in that pod's memory, so
    # an un-pinned load balancer routing a later request for the same
    # session to a different replica gets an unknown-session 404 and the
    # client sees "Session terminated" -- intermittently, invisibly in any
    # single-replica test, and roughly as often as replicas outnumber 1.
    # True (every request self-contained, any replica can serve it) is the
    # only mode that is safe without session-affinity infrastructure, so it
    # is the default. Disabling it trades that safety for the standalone GET
    # SSE stream (server-initiated notifications outside an active
    # tools/call, e.g. notifications/tools/list_changed) -- see
    # docs/architecture.md. mcp_replica_count below backs the startup check
    # that warns when this is disabled at replicaCount > 1.
    mcp_stateless_http: bool = True

    # Chart-supplied replica count (from .Values.broker.replicaCount),
    # purely so app.py's startup check can warn about the unsafe
    # mcp_stateless_http=False + replicaCount>1 combination described above.
    # None outside the chart (e.g. local dev) -- the check is skipped rather
    # than guessing.
    mcp_replica_count: int | None = None

    # Shared cross-replica state store (shared_state.py): a redis:// or
    # rediss:// URL for any redis-protocol server (Redis recommended; Valkey
    # also works). Empty selects the process-local in-memory backend, which is
    # correct for exactly one replica -- _validate_replica_state_config below
    # refuses to start more than one replica without a store unless the escape
    # hatch is set. The URL may embed a password; supply it from a Secret.
    shared_state_url: str | None = None

    # Prefix on every redis key and pub/sub channel the shared state store
    # uses. Two releases on one redis server MUST differ here: pub/sub is not
    # scoped by the redis database number, so a shared prefix makes each
    # release receive the other's cache invalidations, and counters live in
    # one namespace unless the database numbers also differ. The chart sets
    # it to "<release name>:". Changing it orphans the keys written under the
    # old prefix (rate-limit windows, PAT mint windows, auth codes, lint
    # tables), which are short-lived. Ignored without shared_state_url.
    shared_state_key_prefix: str = "af-mcp:"

    # Seconds a backend's service-wide tools/list failure ("unavailable",
    # "timeout") stays on record in the shared state store when no later
    # listing rewrites or clears it (ServiceRegistry.record_list_failure,
    # issue #719). af_list_mcp_servers, /v1/catalog and the daily report
    # read that record; the TTL decides how long a backend nobody has listed
    # since it failed keeps reading "unavailable".
    service_list_failure_ttl_seconds: int = Field(
        default=SERVICE_LIST_FAILURE_TTL_SECONDS, gt=0
    )

    # Escape hatch for running mcp_replica_count > 1 with no shared_state_url.
    # Per-replica state then multiplies the unlock brute-force budget by the
    # replica count and leaves other replica-local caches inconsistent (see
    # docs/architecture.md "Replica consistency"). An explicit choice rather
    # than a silent default.
    allow_per_replica_state: bool = False

    log_level: str = Field(
        default="INFO",
        alias="LOG_LEVEL",
    )

    # Local-development auth bypass. When set to a JSON blob describing a
    # principal, the broker's keycloak_dependency short-circuits and returns
    # that principal *without validating any bearer token*. This exists so
    # `astro dev` can hit `/v1/*` on a locally-running broker without
    # oauth2-proxy in front. The lifespan refuses to start unless
    # ``oidc_issuer`` points at a local host — defence-in-depth against
    # accidental production deployment. Never set this in any chart values,
    # container default, or CI env.
    dev_insecure_principal: str | None = Field(
        default=None,
        alias="BROKER_DEV_INSECURE_PRINCIPAL",
    )

    # Set by the kubelet in every pod. Read only by the dev bypass's boot
    # check, which refuses to start inside Kubernetes whatever the issuer
    # says (a custom cluster domain defeats any hostname suffix list).
    kubernetes_service_host: str | None = None

    # CredentialCache.record_failed_unlock()/check_unlock_rate_limit() count
    # actual failed unlock attempts (a wrong passphrase; a minting-backend
    # failure does not count) per uid -- not plain cache misses from get(), see cache.py --
    # this many are allowed inside the window below before UnlockRateLimitError
    # trips. 5 is generous enough to tolerate a mistyped passphrase but tight
    # enough to slow a brute-force guesser who has read access to a user's
    # ~/.globus.
    credential_unlock_max_failures: int = 5

    # Sliding window, in seconds, over which the failures above are counted.
    # 15 minutes roughly matches how often a browser session's token refresh
    # forces re-authentication anyway, so it rarely inconveniences real users.
    credential_unlock_window_seconds: int = 15 * 60

    # Client ID Metadata Document (CIMD, draft-ietf-oauth-client-id-metadata-
    # document) served at /.well-known/cimd — lets the broker identify itself
    # to backend OAuth 2.1 authorization servers without per-backend Dynamic
    # Client Registration.
    cimd_client_name: str = "AF MCP Broker"

    # Fernet key (urlsafe-base64-encoded 32 bytes) that encrypts the OAuth 2.1
    # flow's `state` token — see oauth_state.py. Required (non-empty) whenever
    # `identity_providers` contains an `oauth21-direct` entry; enforced by
    # `_validate_oauth21_config`. Setting it also enables the MCP OAuth
    # bootstrap (api/mcp_oauth.py), whose consent tickets and authorization
    # codes it encrypts; empty, those routes answer 503.
    broker_state_key: SecretStr = SecretStr("")

    # `iss`/`aud` self-reference embedded in the OAuth 2.1 state token, so a
    # token minted by one deployment is rejected by another. Empty means "use
    # oidc_issuer" — resolved at read time via `oauth21_effective_state_issuer`
    # rather than baked in here, so it always tracks the current oidc_issuer.
    oauth21_state_issuer: str = ""

    # The broker's own CIMD URL (e.g. https://mcp.example.org/.well-known/cimd),
    # used as `client_id` when the broker acts as an OAuth 2.1 client.
    oauth21_client_id: str = ""

    # Canonical origin (scheme + host, no trailing slash) for every
    # externally-visible URL the broker itself constructs in the OAuth 2.1
    # flow: the `redirect_uri` sent to a backend AS at authorize/callback
    # time, and every `redirect_uris` entry in the CIMD document. Both must
    # resolve to the same origin the portal SPA is served from -- the flow's
    # nonce cookie is host-only, so a request-relative callback URL (varying
    # by which ingress host the request arrived on) would drop the cookie on
    # the callback leg. Required (non-empty) whenever `identity_providers`
    # contains an oauth21-direct entry; enforced by `_validate_oauth21_config`.
    # It is also the AS identifier the broker advertises in its own RFC 8414
    # discovery metadata (`issuer`/`authorization_servers`, api/wellknown.py,
    # issue #140) -- but NOT the RFC 9728 `resource` field or the /mcp 401's
    # `resource_metadata` pointer, which self-derive from each request's own
    # host instead, since /mcp answers on more than one Ingress host.
    broker_public_origin: str = ""

    # CIMD client_ids (full metadata-document URLs) the MCP OAuth bootstrap
    # (api/mcp_oauth.py) accepts at /v1/oauth/authorize. Empty (the default)
    # accepts any client, each still shown to the user on the consent screen;
    # a non-empty list refuses every other client before its document is
    # fetched. Parsed from MCP_OAUTH_ALLOWED_CLIENT_IDS as a JSON array.
    mcp_oauth_allowed_client_ids: list[str] = Field(default_factory=list)

    # One entry per identity provider the broker can link a user's account
    # to — either Keycloak's stored-broker-token pattern
    # (`keycloak-brokered`, OIDCProvider) or the broker acting as a direct
    # OAuth 2.1 client (`oauth21-direct`, OAuth21Provider). `alias` doubles
    # as the portal-facing id on GET /v1/identities. Parsed from
    # IDENTITY_PROVIDERS as a JSON array. An empty list is a valid, if
    # degraded, config — a broker with no identity providers configured.
    identity_providers: list[IdentityProviderConfig] = Field(default_factory=list)

    # Which TokenStore implementation backs the oauth21-direct providers above.
    # "in_memory" is single-replica and lost on restart (fine for dev/testing);
    # "vault" persists to Vault/OpenBao KV-v2 via the broker's K8s auth
    # identity — see credentials/vault.py.
    token_store_backend: Literal["in_memory", "vault"] = "in_memory"  # noqa: S105 -- backend selector name, not a secret

    # Vault/OpenBao HTTP API base URL, no trailing slash (e.g.
    # https://vault.example.com). Required when token_store_backend="vault".
    vault_addr: str = ""

    # Vault auth mount point for the K8s auth backend (auth/<mount>/login).
    vault_auth_mount: str = "kubernetes"

    # Vault role the broker's ServiceAccount JWT is exchanged against.
    # Required when token_store_backend="vault".
    vault_auth_role: str = ""

    # Vault KV-v2 secrets engine mount point.
    vault_kv_mount: str = "secret"

    # Root path under the KV mount from which every Vault-backed store's
    # prefix is derived (see VaultKvPaths): records live at
    # {vault_kv_mount}/data/{vault_kv_root}/<store>/.... Required whenever
    # Vault is used (uses_vault); two releases sharing one KV mount need
    # different roots.
    vault_kv_root: str = ""

    # Filesystem path to the broker's own ServiceAccount JWT, projected by
    # Kubernetes automatically whenever a ServiceAccount is set on the pod —
    # no extra volume mount needed at the chart's default.
    vault_sa_token_path: str = "/var/run/secrets/kubernetes.io/serviceaccount/token"  # noqa: S105 -- filesystem path of the mounted SA token, not the token

    # Which TokenRegistryBackend implementation backs the manual bearer-token
    # bootstrap flow (POST/GET/DELETE /v1/tokens, issue #115). "in_memory" is
    # single-replica and lost on restart (fine for dev/testing); "vault"
    # persists to the same Vault/OpenBao instance as token_store_backend
    # above, under VaultKvPaths.token_registry — see token_registry.py.
    token_registry_backend: Literal["in_memory", "vault"] = "in_memory"  # noqa: S105 -- backend selector name, not a secret

    # Grace window (seconds) token_sweep.py's expired-token janitor keeps a
    # record around after its expires_at passes, before removing it from
    # Vault -- see TokenRegistryBackend.sweep_expired's docstring. Default is
    # 7 days: long enough that a recently-expired token still shows up as
    # "expired" (not simply gone) on the portal's token list for a while.
    token_sweep_grace_seconds: int = 7 * 24 * 60 * 60

    # The offboarding sweep (offboarding/, issue #751): a subject the
    # directory reports deleted or disabled, or outside ACCESS_GROUPS,
    # continuously for this many days has its stored credentials, PATs and
    # MCP client approvals removed. While dry_run is true a run only logs and
    # audits what it would remove.
    offboarding_grace_days: int = Field(default=14, ge=0)
    offboarding_dry_run: bool = True

    # Default lifetime (days) for a PAT minted via POST /v1/tokens when the
    # caller doesn't request a specific expires_in_days -- issue #144 step
    # 2a. A never-expiring PAT is an explicit opt-in (MintTokenRequest.
    # never_expires), never the default: a long-lived, unrevoked-by-accident
    # credential that reaches a grid-credential broker deserves a deliberate
    # choice, not a config default nobody looked at twice.
    pat_default_expiry_days: int = 90

    # Confidential Keycloak client the broker authenticates as when calling
    # the Admin REST API to resolve any authenticated principal's current
    # groups/uid/gid/unixname (principal_directory.py's
    # KeycloakPrincipalDirectory) -- client_credentials grant, requires the
    # realm-management client roles `view-users` and `query-groups` (the
    # narrowest roles that satisfy GET .../users/{id} and
    # GET .../users/{id}/groups; see docs/auth.md). Issue #144 step 3 unified
    # groups resolution through this account for JWT callers too, not just
    # PATs -- both empty (the default) is therefore not a degraded-but-
    # working state. app.py's lifespan refuses to start when both are empty
    # unless the dev bypass (BROKER_DEV_INSECURE_PRINCIPAL) is active, which
    # short-circuits this account entirely -- see that lifespan's own
    # comment for the fail-fast reasoning. Deliberately not validated by
    # validate_server_settings the way oauth21_client_id etc. are
    # (_validate_oauth21_config) -- unlike those, this check also depends on
    # dev_insecure_principal and issuer_is_local, which app.py's lifespan
    # already needs to evaluate together for the bypass's own startup check,
    # so doing it there once covers both rather than duplicating the logic.
    keycloak_admin_client_id: str = ""
    keycloak_admin_client_secret: SecretStr = SecretStr("")

    # Broker-wide deadline (seconds) for one backend's share of a tools/list:
    # the whole per-backend listing attempt, list-time credential setup
    # included. A backend that has not answered by then is left out of that
    # listing and recorded as "unavailable" (aggregator.py's
    # _ObservableProxyProvider), so one unresponsive backend cannot hold the
    # response past a client's own timeout. Deliberately separate from
    # ServiceSpec.timeout_seconds, which also caps a tools/call and has to stay
    # much longer.
    mcp_list_timeout_seconds: float = Field(default=10.0, gt=0)

    # Principal cache (principal_cache.py) staleness bounds -- two SEPARATE
    # numbers, not one, because they answer different questions: how often to
    # *try* refreshing (short -- a group removal should propagate quickly),
    # and how long a value may be served *without* a successful refresh
    # before failing closed (long -- a brief Keycloak outage should not lock
    # out every PAT-authenticated caller; this is research infrastructure,
    # not a bank). A cache that served stale forever on failure would have
    # no "eventually distrust this" bound; a principal's authority is too
    # strong a thing to get wrong for that.
    principal_cache_refresh_seconds: float = 45.0
    principal_cache_max_staleness_seconds: float = 6 * 60 * 60.0

    # How often (seconds) a successful refresh that merely *confirms*
    # unchanged attributes still writes to the persistence backend below,
    # refreshing the durability of that knowledge -- a pure content-diff
    # (write only when something changed) would otherwise leave a stable
    # principal's persisted record weeks old, already past
    # principal_cache_max_staleness_seconds by the time a restart ever
    # happens, defeating the point of persisting at all. See
    # principal_cache.py's module docstring for the full write-amplification
    # arithmetic. Default (3 hours) is deliberately comfortably below the
    # default max_staleness_seconds (6 hours, i.e. half of it) so a healthy,
    # reachable system always has a persisted record well inside the
    # staleness bound. A *changed* value still persists immediately,
    # regardless of this interval.
    principal_cache_heartbeat_seconds: float = 3 * 60 * 60.0

    # Which PrincipalCacheBackend implementation persists the principal
    # cache above so a cold start doesn't lose every principal's last-known
    # attributes (issue #144 step 2b). "in_memory" is single-replica and
    # lost on restart (fine for dev/testing, and the pre-existing behavior
    # before this setting existed); "vault" persists to the same
    # Vault/OpenBao instance as token_store_backend/token_registry_backend
    # above, under VaultKvPaths.principal_cache — see principal_cache.py.
    principal_cache_backend: Literal["in_memory", "vault"] = "in_memory"

    # Keycloak user-profile attribute keys `principal_directory.py`'s
    # KeycloakPrincipalDirectory reads a PAT-authenticated principal's POSIX
    # identity from (Admin REST API `GET .../users/{id}`'s `attributes` map
    # -- issue #148). Defaults match AF's own profile attribute names; a
    # facility whose POSIX identity is LDAP-federated under different names
    # (the common spelling is `uidNumber`/`gidNumber`) overrides these rather
    # than the broker hardcoding AF's convention -- same reasoning as #125's
    # group_permissions. Unlike these, the JWT path (`identity.py`'s
    # `_extract_principal`) is NOT affected by this setting: a token's
    # `posix.uid`/`posix.gid`/`posix.unixname` claim shape is fixed by
    # convention (Keycloak's User Attribute mappers already normalize
    # whatever the underlying profile attribute is named into that shape),
    # so only the PAT path, which reads the Admin REST API directly with no
    # mapper in between, needs to know the real attribute name.
    posix_uid_attribute: str = "uid"
    posix_gid_attribute: str = "gid"
    posix_unixname_attribute: str = "unixname"

    # Whether `principal_directory.py` matches an authenticated principal's
    # group membership by Keycloak's group ``path`` (e.g. ``/atlas/users``)
    # instead of its bare ``name`` (e.g. ``atlas``). Issue #144 step 3
    # unified groups resolution through this same directory for every
    # credential type, so this setting governs JWT and PAT callers
    # identically -- there is no separate JWT-side mapper
    # convention it needs to be kept consistent with (see docs/auth.md's
    # "Keycloak: Group Membership mapper" section). Default False (bare
    # name) matches ``policy.yaml``'s ``group_permissions`` keys directly.
    principal_directory_group_full_path: bool = False

    # --- AF Broker Identity Token (issue #162): the broker's own RS256
    # signing key for the short-TTL identity-assertion JWTs
    # BrokerIssuedProvider mints for AF-native backends (identityProviders
    # type "broker-issued"). Filesystem path to the private key PEM,
    # mounted from a Secret in the chart (broker.identityToken.
    # existingSigningKeySecret): secret material comes from a mounted
    # file, never an inline env value. Empty means the feature is unconfigured: valid
    # for local dev, but app.py's lifespan refuses to start when a
    # broker-issued identityProviders entry exists without it (fail-closed,
    # like the unreachable_permissions/ungated_services checks).
    broker_signing_key_file: str = ""

    # Directory of ADDITIONAL public key PEMs (files named *.pem) published
    # in /.well-known/jwks.json alongside the active signing key, so a new
    # key can be published before first use and the old one retired after an
    # overlap window -- see docs/auth.md's key-rotation procedure. Public
    # material only; the private half of a retiring key never needs to be
    # here.
    broker_additional_public_keys_dir: str = ""

    # `iss` claim minted into every AF Broker Identity Token. Empty means
    # "use broker_public_origin" -- resolved at read time via
    # `broker_token_effective_issuer` (same shape as
    # `oauth21_effective_state_issuer`), which is the natural default since
    # consumers verify against {origin}/.well-known/jwks.json.
    broker_token_issuer: str = ""

    # Lifetime (seconds) of each minted AF Broker Identity Token. The
    # default is deliberately 2x the credential layer's default
    # min-remaining floor (`issue(min_remaining_seconds=300)`, see
    # credentials/base.py): CredentialCache only serves an entry with at
    # least that many seconds left, so a TTL at or below the floor would
    # make every issue() a cache miss and a fresh mint -- functionally fine
    # but defeating the cache entirely. Keep this comfortably above 300.
    broker_token_ttl_seconds: int = 600

    # HTCondor credmon integration (docs/credmon.md). When enabled, each
    # credential redeem endpoint also accepts a credmon top token -- an AF
    # Broker Identity Token with aud ``{credmon_audience_prefix}{kind}``
    # (e.g. ``af-credmon/krb5``) -- and serves the caller's credential from
    # that kind's first configured identity target, the same default the
    # user-facing /v1 surfaces use. Off by default: most deployments have no
    # HTCondor credd.
    credmon_enabled: bool = False
    credmon_audience_prefix: str = "af-credmon/"
    # The storer (credmon/storer.py) pushes each linked user's top token to
    # credd through golang-htcondor's htcondor-api. The bearer token read
    # from credmon_htcondor_api_token_file must map to an identity listed in
    # credd's CRED_SUPER_USERS, since it stores on behalf of other users.
    # Both are required when credmon_enabled (validated below).
    credmon_htcondor_api_url: AnyHttpUrl | None = None
    credmon_htcondor_api_token_file: str | None = None
    # The pool's user domain (HTCondor UID_DOMAIN, e.g. "example.org"):
    # credd only accepts the user a credential is stored for as
    # <unixname>@<domain>. Required when credmon_enabled.
    credmon_user_domain: str | None = None
    # credd service name = credmon_service_prefix + kind (af_krb5, ...): the
    # names jobs list in use_oauth_services and find in $_CONDOR_CREDS.
    credmon_service_prefix: str = "af_"
    credmon_kinds: list[CredmonKindName] = Field(
        default_factory=lambda: list(_DEFAULT_CREDMON_KINDS)
    )
    # Top tokens outlive a sync interval comfortably so one missed cycle
    # (htcondor-api briefly down) never strands running jobs.
    credmon_top_token_ttl_seconds: int = 86400
    credmon_sync_interval_seconds: int = 14400

    @property
    def broker_token_effective_issuer(self) -> str:
        """``broker_token_issuer`` if set, else ``broker_public_origin``.

        Computed at read time (like ``oauth21_effective_state_issuer``) so it
        always reflects the current value of either field rather than a value
        frozen at construction time.
        """
        return self.broker_token_issuer or self.broker_public_origin

    @property
    def oauth21_effective_state_issuer(self) -> str:
        """``oauth21_state_issuer`` if set, else ``oidc_issuer``.

        Computed at read time (like ``oidc_backchannel_url``) so it always
        reflects the current value of either field rather than a value frozen
        at construction time.
        """
        return self.oauth21_state_issuer or self.oidc_issuer

    @property
    def support_contact(self) -> str:
        """The phrase a user-facing message puts after "Contact".

        ``"<support_name> (<support_url>)"`` when both are set, the one that
        is set when only one is, else ``SUPPORT_CONTACT_FALLBACK``. Every
        message that tells the user to contact someone uses it, so the
        wording is the same everywhere.
        """
        if self.support_name and self.support_url:
            return f"{self.support_name} ({self.support_url})"
        return self.support_name or self.support_url or SUPPORT_CONTACT_FALLBACK

    @property
    def api_docs_routes(self) -> ApiDocsRoutes:
        """Return FastAPI's default docs and schema paths when ``expose_api_docs`` is set, otherwise ``None`` for each."""
        if self.expose_api_docs:
            return {
                "docs_url": "/docs",
                "redoc_url": "/redoc",
                "openapi_url": "/openapi.json",
            }
        return {"docs_url": None, "redoc_url": None, "openapi_url": None}

    @property
    def uses_vault(self) -> bool:
        """Whether any configured subsystem persists state in Vault.

        True when a backend selector names ``vault`` or an x509, krb5-token or
        servicex-token ``identity_providers`` entry is configured (those
        persist in Vault with no in-memory fallback). It is the one predicate
        deciding both that ``_validate_vault_config`` requires the connection
        settings and that the broker builds a Vault client at startup.
        """
        return (
            self.token_store_backend == "vault"  # noqa: S105 -- backend selector name, not a secret
            or self.token_registry_backend == "vault"  # noqa: S105 -- backend selector name, not a secret
            or self.principal_cache_backend == "vault"
            or self.maintenance_mode_backend == "vault"
            or any(
                p.type in ("x509", "krb5-token", "servicex-token")
                for p in self.identity_providers
            )
        )

    @property
    def oidc_backchannel_url(self) -> str:
        """Realm URL for server-to-server Keycloak calls.

        ``oidc_internal_url`` if set, else ``oidc_issuer``. Every back-channel
        call (JWKS, token endpoint, Admin REST API, brokered-token fetch) must
        build its URL from this; ``oidc_issuer`` itself is reserved for token
        identity -- `iss` validation and anything embedded in minted tokens.
        """
        return self.oidc_internal_url or self.oidc_issuer

    @property
    def oidc_jwks_uri(self) -> str:
        """JWKS endpoint at the standard OIDC discovery path."""
        return f"{self.oidc_backchannel_url.rstrip('/')}/protocol/openid-connect/certs"

    @property
    def vault_kv_paths(self) -> VaultKvPaths:
        """The KV prefix of every Vault-backed store, derived from ``vault_kv_root``.

        Raises when the root is empty, which ``_validate_vault_config`` already
        refuses at boot whenever ``uses_vault`` holds.
        """
        return VaultKvPaths(root=self.vault_kv_root)

    @property
    def vault(self) -> VaultConfig | None:
        """The Vault connection settings, or None when no configured subsystem uses Vault (``uses_vault``)."""
        if not self.uses_vault:
            return None
        return self.vault_connection

    @property
    def vault_connection(self) -> VaultConfig:
        """The Vault connection settings, for code that runs only when a configured subsystem uses Vault.

        Raises a validation error naming the unset field otherwise, which
        ``_validate_vault_config`` already refuses at boot whenever
        ``uses_vault`` holds.
        """
        return VaultConfig(
            addr=self.vault_addr,
            auth_mount=self.vault_auth_mount,
            auth_role=self.vault_auth_role,
            kv_mount=self.vault_kv_mount,
            sa_token_path=self.vault_sa_token_path,
        )

    @property
    def credmon_api(self) -> CredmonApiConfig | None:
        """The htcondor-api settings when ``credmon_enabled``, else None."""
        if not self.credmon_enabled:
            return None
        # Parsed rather than constructed: ``_validate_credmon_config`` has
        # already refused the unset values, and validating them again here
        # is what proves them present to the type checker.
        return CredmonApiConfig.model_validate(
            {
                "url": self.credmon_htcondor_api_url,
                "token_file": self.credmon_htcondor_api_token_file,
                "user_domain": self.credmon_user_domain,
                "vault": self.vault,
            }
        )

    @property
    def usage_store(self) -> UsageStoreConfig:
        """The usage store selected by ``usage_store_backend``, carrying the settings it needs."""
        backend = self.usage_store_backend
        match backend:
            case "in_memory":
                return InMemoryUsageStoreConfig()
            case "postgres":
                return PostgresUsageStoreConfig()
            case _:
                assert_never(backend)

    def _vault_selectable_backend(
        self, backend: Literal["in_memory", "vault"]
    ) -> VaultSelectableBackendConfig:
        match backend:
            case "in_memory":
                return InMemoryBackendConfig()
            case "vault":
                # Parsed so ``_validate_vault_config``'s guarantee is
                # re-proved by the model rather than assumed.
                return VaultBackendConfig.model_validate({"vault": self.vault})
            case _:
                assert_never(backend)

    @property
    def token_store(self) -> VaultSelectableBackendConfig:
        """The OAuth 2.1 token store selected by ``token_store_backend``, carrying the settings it needs."""
        return self._vault_selectable_backend(self.token_store_backend)

    @property
    def token_registry(self) -> VaultSelectableBackendConfig:
        """The token registry selected by ``token_registry_backend``, carrying the settings it needs."""
        return self._vault_selectable_backend(self.token_registry_backend)

    @property
    def principal_cache(self) -> VaultSelectableBackendConfig:
        """The principal cache selected by ``principal_cache_backend``, carrying the settings it needs."""
        return self._vault_selectable_backend(self.principal_cache_backend)

    @property
    def maintenance_store(self) -> MaintenanceStoreConfig:
        """The maintenance-mode store selected by ``maintenance_mode_backend``, carrying the settings it needs."""
        backend = self.maintenance_mode_backend
        match backend:
            case "in_memory":
                return InMemoryMaintenanceStoreConfig()
            case "vault":
                return VaultMaintenanceStoreConfig.model_validate({"vault": self.vault})
            case "postgres":
                return PostgresMaintenanceStoreConfig()
            case _:
                assert_never(backend)

    @model_validator(mode="before")
    @classmethod
    def _refuse_removed_env_vars(cls, data: Any) -> Any:
        """Refuse to boot while a removed or renamed variable is still set, so a forgotten value fails loudly instead of being ignored.

        The variables in ``_REMOVED_ENV_VARS`` are no longer fields, so
        pydantic-settings would ignore them; this reads the environment
        itself.
        """
        for name, detail in _REMOVED_ENV_VARS.items():
            if os.environ.get(name):
                raise ValueError(detail)
        return data

    @model_validator(mode="after")
    def _validate_credmon_config(self) -> Settings:
        """Fail startup loudly when the credmon integration is half-configured (docs/credmon.md) -- the storer would otherwise only fail at its first cycle, after the broker reported healthy."""
        if self.credmon_top_token_ttl_seconds <= self.credmon_sync_interval_seconds:
            raise ValueError(
                "credmon_top_token_ttl_seconds (CREDMON_TOP_TOKEN_TTL_SECONDS) "
                "must exceed credmon_sync_interval_seconds "
                "(CREDMON_SYNC_INTERVAL_SECONDS): a top token that expires "
                "before the next cycle replaces it leaves jobs without "
                "credentials for the gap."
            )
        if not self.credmon_enabled:
            return self
        for field_name, env_name in (
            ("credmon_htcondor_api_url", "CREDMON_HTCONDOR_API_URL"),
            ("credmon_htcondor_api_token_file", "CREDMON_HTCONDOR_API_TOKEN_FILE"),
            ("credmon_user_domain", "CREDMON_USER_DOMAIN"),
        ):
            if not getattr(self, field_name):
                log.error("config.credmon_invalid", missing=field_name)
                raise ValueError(
                    f"{field_name} ({env_name}) must be set when "
                    "credmon_enabled is true -- the storer needs it to store "
                    "top tokens in credd through htcondor-api."
                )
        if not self.uses_vault:
            log.error("config.credmon_invalid", missing="vault")
            raise ValueError(
                "CREDMON_ENABLED requires Vault: the storer enumerates linked "
                "users from the Vault-backed identity stores and coordinates "
                "replicas through a Vault lease. Select a vault backend "
                "(TOKEN_STORE_BACKEND, TOKEN_REGISTRY_BACKEND, "
                "PRINCIPAL_CACHE_BACKEND or MAINTENANCE_MODE_BACKEND) or "
                "configure an x509, krb5-token or servicex-token "
                "identity_providers entry, and set VAULT_ADDR."
            )
        return self

    @field_validator(
        "access_groups",
        "trusted_proxy_ips",
        "display_name_attributes",
        "feedback_notify_channels",
        "feedback_notify_events",
        "report_daily_channels",
        mode="before",
    )
    @classmethod
    def _parse_comma_list(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.split(",")
        if isinstance(value, list):
            return [entry.strip() for entry in value if entry.strip()]
        return value

    @field_validator("trusted_proxy_ips")
    @classmethod
    def _validate_trusted_proxy_ips(cls, value: list[str]) -> list[str]:
        if value == ["*"]:
            return value
        try:
            for entry in value:
                # strict, as uvicorn parses it: a CIDR with host bits set
                # would otherwise be silently trusted as nothing.
                ipaddress.ip_network(entry)
        except ValueError:
            valid = False
        else:
            valid = bool(value)
        if not valid:
            raise ValueError(
                "trusted_proxy_ips (TRUSTED_PROXY_IPS) must be a lone '*' or "
                "a comma-separated list of IP addresses and CIDRs."
            )
        return value

    @field_validator("support_url")
    @classmethod
    def _validate_support_url(cls, value: str) -> str:
        # The same rule as the chart schema's support.url: the portal renders
        # it as a link, so only a scheme that is safe there is accepted.
        if value and not _SUPPORT_URL.fullmatch(value):
            raise ValueError(
                "support_url (SUPPORT_URL) must be empty, an https:// URL or a "
                "mailto: address."
            )
        return value

    @field_validator("broker_token_ttl_seconds")
    @classmethod
    def _validate_broker_token_ttl(cls, value: int, info: ValidationInfo) -> int:
        if value < 1:
            raise ValueError(
                f"{info.field_name} must be >= 1; see the field comment for "
                "why it should also stay comfortably above the credential "
                "layer's 300s min-remaining floor."
            )
        return value

    @field_validator(
        "credential_unlock_max_failures", "credential_unlock_window_seconds"
    )
    @classmethod
    def _validate_positive_rate_limit(cls, value: int, info: ValidationInfo) -> int:
        if value < 1:
            raise ValueError(
                f"{info.field_name} must be >= 1; a zero or negative value "
                "disables the rate limit instead of tuning it, defeating "
                "its purpose as a brute-force defence."
            )
        return value

    @model_validator(mode="after")
    def _validate_unique_identity_provider_aliases(self) -> Settings:
        """Refuse two ``identity_providers`` entries with the same alias -- the alias keys the wired providers, the Vault paths and ``GET /v1/identities``, so the later entry would silently replace the earlier one."""
        aliases = [p.alias for p in self.identity_providers]
        duplicates = sorted({alias for alias in aliases if aliases.count(alias) > 1})
        if duplicates:
            log.error(
                "config.identity_providers_invalid",
                reason="duplicate identity provider alias",
                aliases=duplicates,
            )
            raise ValueError(
                f"identity_providers aliases {duplicates} are used by more "
                "than one entry -- each entry needs its own alias."
            )
        return self

    def validate_server_settings(self) -> None:
        """Refuse to start the server when a setting only the server reads is missing: what an ``oauth21-direct`` linking flow needs, and each notification channel's credential.

        The server calls this at startup, before it serves (app.py's
        lifespan). Settings themselves do not require these, so a job that
        never runs a linking flow or delivers a notification (the credmon
        sync, the daily report) runs without them (issue #753).
        """
        for channel in self.notification_channels:
            channel.require_credential()
        self._validate_oauth21_config()

    def _validate_oauth21_config(self) -> None:
        """Fail startup loudly when an ``oauth21-direct`` identity provider is configured but the settings it depends on are not — a half-configured OAuth21Provider would otherwise fail at first request instead of at boot."""
        if not any(p.type == "oauth21-direct" for p in self.identity_providers):
            return
        if not self.broker_state_key.get_secret_value():
            log.error(
                "config.oauth21_invalid",
                reason=(
                    "broker_state_key is empty but an oauth21-direct "
                    "identity provider is configured"
                ),
            )
            raise ValueError(
                "broker_state_key (BROKER_STATE_KEY) must be set when "
                "identity_providers contains an oauth21-direct entry — it "
                "protects in-flight OAuth 2.1 linking flows."
            )
        oauth21_providers = [
            p for p in self.identity_providers if p.type == "oauth21-direct"
        ]
        if not self.oauth21_client_id and any(
            p.client_id is None for p in oauth21_providers
        ):
            log.error(
                "config.oauth21_invalid",
                reason=(
                    "oauth21_client_id is empty but an oauth21-direct "
                    "identity provider without its own client_id is configured"
                ),
            )
            raise ValueError(
                "oauth21_client_id (OAUTH21_CLIENT_ID) must be set when "
                "identity_providers contains an oauth21-direct entry without "
                "its own client_id — it identifies the broker as an OAuth 2.1 "
                "client via its CIMD document."
            )
        # Two aliases differing only in non-alphanumeric characters map to
        # the same secret env var; sharing one secret between two backend
        # ASes is never intended, so refuse rather than guess.
        # IDENTITY_PROVIDER_ALIAS_PATTERN admits both "-" and "_", so two
        # distinct aliases such as "cern-gitlab" and "cern_gitlab" reach this
        # check.
        secret_env_vars = [
            p.client_secret_env_var for p in oauth21_providers if p.confidential
        ]
        duplicates = sorted(
            {name for name in secret_env_vars if secret_env_vars.count(name) > 1}
        )
        if duplicates:
            log.error(
                "config.oauth21_invalid",
                reason="confidential oauth21-direct aliases share a secret env var",
                env_vars=duplicates,
            )
            raise ValueError(
                f"confidential oauth21-direct providers share {duplicates} -- "
                "rename one alias so each maps to its own "
                "OAUTH21_CLIENT_SECRET_<ALIAS> env var."
            )
        if not self.broker_public_origin:
            log.error(
                "config.oauth21_invalid",
                reason=(
                    "broker_public_origin is empty but an oauth21-direct "
                    "identity provider is configured"
                ),
            )
            raise ValueError(
                "broker_public_origin (BROKER_PUBLIC_ORIGIN) must be set when "
                "identity_providers contains an oauth21-direct entry — it is "
                "the canonical origin for the redirect_uri the broker sends "
                "to a backend AS and for the redirect_uris advertised in the "
                "CIMD document; the two must always agree."
            )
        for provider in oauth21_providers:
            provider.client_secret  # noqa: B018 -- read for its check

    @model_validator(mode="after")
    def _validate_broker_public_origin_format(self) -> Settings:
        """Validate ``broker_public_origin``'s shape whenever it is set, regardless of which feature required it (oauth21-direct linking or the MCP OAuth bootstrap's discovery metadata) -- split out from `_validate_oauth21_config` so both callers get the same format check instead of only whichever validator historically ran first."""
        if not self.broker_public_origin:
            return self
        if self.broker_public_origin.endswith("/"):
            raise ValueError(
                "broker_public_origin (BROKER_PUBLIC_ORIGIN) must not have a "
                "trailing slash — it is concatenated directly with a "
                "leading-slash path, e.g. f'{broker_public_origin}/v1/oauth/"
                "callback/{alias}'."
            )
        try:
            AnyHttpUrl(self.broker_public_origin)
        except ValidationError as exc:
            raise ValueError(
                "broker_public_origin (BROKER_PUBLIC_ORIGIN) must be a valid "
                f"http(s) URL: {exc}"
            ) from exc
        return self

    @model_validator(mode="after")
    def _validate_vault_config(self) -> Settings:
        """Fail startup loudly when any Vault-backed store is selected but the settings they depend on are not — a half-configured VaultTokenStore/VaultTokenRegistryBackend/VaultPrincipalCacheBackend/VaultMaintenanceModeStore/VaultX509Store/Krb5VaultStore/VaultServiceXStore would otherwise fail at first request instead of at boot (see also wiring/vault.py's startup trial authentication). All seven stores share the same Vault connection settings (only their derived KV prefix differs), so one validator covers any or all being selected. An x509 identity_providers entry always implies the x509 store: proxies and passphrases persist in Vault, there is no in-memory fallback. A krb5-token identity_providers entry always implies the krb5 store, unconditionally (service_url is mandatory on every entry), and a given entry can't declare ahead of time whether any caller will ever request its optional "remember" persistence, so deferring the requirement to first use would be exactly the silent-runtime-failure trap this validator otherwise exists to avoid. A servicex-token identity_providers entry always implies the ServiceX store too, unconditionally, the same reasoning as krb5-token: the refresh token it vaults has no in-memory fallback either."""
        if not self.uses_vault:
            return self
        if not self.vault_addr:
            log.error(
                "config.vault_invalid",
                reason=(
                    "vault_addr is empty but token_store_backend, "
                    "token_registry_backend, principal_cache_backend, "
                    "and/or maintenance_mode_backend is 'vault', or "
                    "an x509, krb5-token, or servicex-token "
                    "identity_providers entry is configured"
                ),
            )
            raise ValueError(
                "vault_addr (VAULT_ADDR) must be set when token_store_backend, "
                "token_registry_backend, principal_cache_backend, or "
                "maintenance_mode_backend is 'vault' or an x509, "
                "krb5-token, or servicex-token identity_providers entry is "
                "configured (their credential material persists in Vault, "
                "with no in-memory fallback)."
            )
        if not self.vault_auth_role:
            log.error(
                "config.vault_invalid",
                reason=(
                    "vault_auth_role is empty but token_store_backend, "
                    "token_registry_backend, principal_cache_backend, "
                    "and/or maintenance_mode_backend is 'vault', or "
                    "an x509, krb5-token, or servicex-token "
                    "identity_providers entry is configured"
                ),
            )
            raise ValueError(
                "vault_auth_role (VAULT_AUTH_ROLE) must be set when "
                "token_store_backend, token_registry_backend, "
                "principal_cache_backend, or maintenance_mode_backend is "
                "'vault' or an x509, krb5-token, or servicex-token "
                "identity_providers entry is configured (their credential "
                "material persists in Vault, with no in-memory fallback)."
            )
        if not self.vault_kv_root.strip("/"):
            log.error(
                "config.vault_invalid",
                reason="vault_kv_root is empty but a Vault-backed store is configured",
            )
            raise ValueError(
                "vault_kv_root (VAULT_KV_ROOT) must be set when token_store_backend, "
                "token_registry_backend, principal_cache_backend, or "
                "maintenance_mode_backend is 'vault' or an x509, krb5-token, or "
                "servicex-token identity_providers entry is configured -- every "
                "store's KV prefix is derived from it."
            )
        return self

    @property
    def postgres(self) -> PostgresConfig | None:
        """The platform database and its pool size, or None when no feature keeps state in Postgres (then no pool is opened)."""
        if not self._postgres_features():
            return None
        # Parsed so ``_validate_postgres_config``'s guarantee is re-proved by
        # the model rather than assumed.
        return PostgresConfig.model_validate(
            {"dsn": self.postgres_dsn, "pool_max_size": self.postgres_pool_max_size}
        )

    def _postgres_features(self) -> list[str]:
        """Describe each selected feature that keeps state in Postgres, for the boot error that names them."""
        return [
            description
            for description, selected in (
                (
                    "usage_store_backend (USAGE_STORE_BACKEND) is 'postgres'",
                    self.usage_store_backend == "postgres",
                ),
                (
                    "maintenance_mode_backend (MAINTENANCE_MODE_BACKEND) is 'postgres'",
                    self.maintenance_mode_backend == "postgres",
                ),
                (
                    "feedback_enabled (FEEDBACK_ENABLED) is true",
                    self.feedback_enabled,
                ),
                (
                    "notification_channels (NOTIFICATION_CHANNELS) is set",
                    bool(self.notification_channels),
                ),
                (
                    "report_daily_channels (REPORT_DAILY_CHANNELS) is set",
                    bool(self.report_daily_channels),
                ),
            )
            if selected
        ]

    @model_validator(mode="after")
    def _validate_postgres_config(self) -> Settings:
        """Fail startup loudly when a feature that keeps state in Postgres is selected without ``postgres_dsn`` -- a half-configured store would otherwise fail at first request instead of at boot, same rationale as ``_validate_vault_config``."""
        features = self._postgres_features()
        if not features or (
            self.postgres_dsn is not None and self.postgres_dsn.get_secret_value()
        ):
            return self
        log.error(
            "config.postgres_invalid",
            reason=f"postgres_dsn is empty but {' and '.join(features)}",
        )
        raise ValueError(
            f"postgres_dsn (POSTGRES_DSN) must be set when {' and '.join(features)}: "
            "the platform keeps its state in one Postgres database, typically "
            "the `uri` key of a Crunchy PGO `<cluster>-pguser-<user>` secret "
            "(chart value broker.postgres.existingSecret)."
        )

    @model_validator(mode="after")
    def _validate_notification_config(self) -> Settings:
        """Fail startup loudly on a duplicate channel name, a feature naming a channel that is not defined, or an unknown event -- a typo would otherwise silently send nothing."""
        names = [channel.name for channel in self.notification_channels]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        undefined = sorted(set(self.feedback_notify_channels) - set(names))
        report_undefined = sorted(set(self.report_daily_channels) - set(names))
        unknown_events = sorted(
            set(self.feedback_notify_events) - FEEDBACK_NOTIFY_EVENTS
        )
        problems = []
        if duplicates:
            problems.append(
                f"NOTIFICATION_CHANNELS defines {', '.join(map(repr, duplicates))} "
                "more than once"
            )
        if undefined:
            problems.append(
                "FEEDBACK_NOTIFY_CHANNELS names "
                f"{', '.join(map(repr, undefined))}, not defined in "
                "NOTIFICATION_CHANNELS"
            )
        if report_undefined:
            problems.append(
                "REPORT_DAILY_CHANNELS names "
                f"{', '.join(map(repr, report_undefined))}, not defined in "
                "NOTIFICATION_CHANNELS"
            )
        if unknown_events:
            problems.append(
                f"FEEDBACK_NOTIFY_EVENTS names {', '.join(map(repr, unknown_events))}; "
                f"known events: {', '.join(sorted(FEEDBACK_NOTIFY_EVENTS))}"
            )
        if not problems:
            return self
        log.error("config.notifications_invalid", reason="; ".join(problems))
        raise ValueError("; ".join(problems) + ".")

    @model_validator(mode="after")
    def _validate_replica_state_config(self) -> Settings:
        """Refuse more than one replica with per-replica state unless ``allow_per_replica_state`` is set."""
        if (
            not self.shared_state_url
            and not self.allow_per_replica_state
            and self.mcp_replica_count is not None
            and self.mcp_replica_count > 1
        ):
            raise ValueError(
                "mcp_replica_count > 1 requires shared_state_url "
                "(SHARED_STATE_URL): state such as the unlock rate limiter "
                "must agree across replicas. Set it, or set "
                "allow_per_replica_state (ALLOW_PER_REPLICA_STATE=true) to "
                "accept per-replica state -- see docs/architecture.md "
                '"Replica consistency".'
            )
        return self

    @model_validator(mode="after")
    def _validate_otlp_endpoint(self) -> Settings:
        """Refuse an enabled OTel signal with no collector endpoint (transport is shared)."""
        enabled = {
            "TRACING_ENABLED": self.tracing_enabled,
            "OTEL_METRICS_ENABLED": self.otel_metrics_enabled,
            "USAGE_EVENTS_OTLP_ENABLED": self.usage_events_otlp_enabled,
        }
        for setting, is_on in enabled.items():
            if is_on and not self.otel_exporter_otlp_endpoint:
                raise ValueError(
                    f"{setting} is enabled but OTEL_EXPORTER_OTLP_ENDPOINT is "
                    "not set: the OTLP collector endpoint is shared by every "
                    "OTel signal and must be configured for any of them."
                )
        return self

    model_config = {"env_file": ".env", "extra": "ignore"}


@lru_cache
def get_settings() -> Settings:
    """Return a process-wide cached Settings instance.

    Use as a FastAPI dependency (``Depends(get_settings)``) so ``.env`` is read
    once at first access rather than re-instantiated on every request.
    """
    return Settings()
