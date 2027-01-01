"""The broker's CronJobs (issue #663), rendered live with ``helm``: each runs one ``af-mcp-broker`` command through the shared job helper, only when its feature needs it, its pods never match the broker Service, and the job NetworkPolicy renders whenever any of them does."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
import structlog.testing
import yaml
from config_chart_env_support import _clear_settings_env
from offboarding_support import seed_oauth21_link
from vault_fakes import FakeVault, make_vault_kv

from af_mcp_broker.config import Settings
from af_mcp_broker.reports.run import run_daily_report
from af_mcp_broker.wiring import credmon_job, offboarding_job
from af_mcp_broker.wiring.credmon_job import run_credmon_sync
from af_mcp_broker.wiring.offboarding_job import run_offboarding_sweep

if TYPE_CHECKING:
    from contextlib import AsyncExitStack

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CHART = _REPO_ROOT / "charts" / "af-mcp-platform"
_CI_VALUES = sorted((_CHART / "ci").glob("*-values.yaml"))
_BASE_VALUES = _CHART / "ci" / "test-values.yaml"
_CREDMON_VALUES = _CHART / "ci" / "credmon-values.yaml"
# Every store in-memory: nothing reads Vault.
_MINIMAL_VALUES = (
    _REPO_ROOT
    / "broker"
    / "tests"
    / "data"
    / "chart_values_schema"
    / "minimal-base.yaml"
)

_POSTGRES = (
    "broker.postgres.existingSecret.name=example-dsn",
    "broker.postgres.networkPolicy.podSelector.app=postgres",
)
_ROLLUP = (*_POSTGRES, "broker.usage.backend=postgres")
_NO_SWEEP = ("tokenSweep.enabled=false",)

_JOB_POLICY = ("NetworkPolicy", "af-mcp-platform-broker-job")
_ROLLUP_JOB = ("CronJob", "af-mcp-platform-broker-usage-rollup")
_CREDMON_JOB = ("CronJob", "af-mcp-platform-broker-credmon-sync")
_SWEEP_JOB = ("CronJob", "af-mcp-platform-broker-token-sweep")
_OFFBOARDING = ("broker.offboarding.enabled=true",)
_NO_OFFBOARDING = ("broker.offboarding.enabled=false",)
_OFFBOARDING_JOB = ("CronJob", "af-mcp-platform-broker-offboarding-sweep")


def _helm_template(
    values: Path, *sets: str, overlay: Path | None = None
) -> subprocess.CompletedProcess[str]:
    command = [
        "helm",
        "template",
        "af-mcp-platform",
        str(_CHART),
        "--set",
        "image.broker.tag=sha-test",
        "--set",
        "image.portal.tag=sha-test",
        "-f",
        str(values),
    ]
    if overlay is not None:
        command += ["-f", str(overlay)]
    for assignment in sets:
        command += ["--set", assignment]
    return subprocess.run(command, check=False, capture_output=True, text=True)


def _render(
    *sets: str, values: Path = _BASE_VALUES, overlay: Path | None = None
) -> dict[tuple[str, str], Any]:
    result = _helm_template(values, *sets, overlay=overlay)
    assert result.returncode == 0, result.stderr
    return {
        (doc["kind"], doc["metadata"]["name"]): doc
        for doc in yaml.safe_load_all(result.stdout)
        if doc
    }


def _pod(cronjob: dict[str, Any]) -> dict[str, Any]:
    return cronjob["spec"]["jobTemplate"]["spec"]["template"]


def _container(cronjob: dict[str, Any]) -> dict[str, Any]:
    [container] = _pod(cronjob)["spec"]["containers"]
    return container


def _env(container: dict[str, Any]) -> dict[str, Any]:
    return {
        var["name"]: var.get("value", var.get("valueFrom")) for var in container["env"]
    }


# --- every job ---------------------------------------------------------------


@pytest.mark.parametrize("values", _CI_VALUES, ids=lambda path: path.name)
def test_no_cronjob_pod_matches_the_broker_service_selector(values: Path) -> None:
    """A job pod the broker Service selects would be sent /mcp and /v1 requests it cannot answer."""
    docs = _render("tokenSweep.enabled=true", values=values)
    selector = docs[("Service", "af-mcp-platform-broker")]["spec"]["selector"]
    cronjobs = [doc for (kind, _), doc in docs.items() if kind == "CronJob"]

    assert cronjobs
    for cronjob in cronjobs:
        labels = _pod(cronjob)["metadata"]["labels"]
        assert not selector.items() <= labels.items(), cronjob["metadata"]["name"]
        assert labels["app.kubernetes.io/component"] == "broker-job"


def test_the_ci_values_render_every_broker_job() -> None:
    names = set()
    for values in _CI_VALUES:
        docs = _render("tokenSweep.enabled=true", *_OFFBOARDING, values=values)
        names |= {name for (kind, name) in docs if kind == "CronJob"}

    assert {
        "af-mcp-platform-broker-daily-report",
        "af-mcp-platform-broker-usage-rollup",
        "af-mcp-platform-broker-credmon-sync",
        "af-mcp-platform-broker-token-sweep",
        "af-mcp-platform-broker-offboarding-sweep",
    } <= names


@pytest.mark.parametrize(
    ("sets", "values", "cronjob"),
    [
        ((*_NO_SWEEP, *_NO_OFFBOARDING, *_ROLLUP), _BASE_VALUES, _ROLLUP_JOB),
        ((*_NO_SWEEP, *_NO_OFFBOARDING), _CREDMON_VALUES, _CREDMON_JOB),
        (_NO_OFFBOARDING, _BASE_VALUES, _SWEEP_JOB),
        ((*_NO_SWEEP, *_OFFBOARDING), _BASE_VALUES, _OFFBOARDING_JOB),
    ],
    ids=["usage-rollup", "credmon-sync", "token-sweep", "offboarding-sweep"],
)
def test_each_job_alone_gets_the_job_network_policy(
    sets: tuple[str, ...], values: Path, cronjob: tuple[str, str]
) -> None:
    docs = _render(*sets, values=values)
    broker_policy = docs[("NetworkPolicy", "af-mcp-platform-broker")]
    job_policy = docs[_JOB_POLICY]
    labels = _pod(docs[cronjob])["metadata"]["labels"]

    assert job_policy["spec"]["podSelector"]["matchLabels"].items() <= labels.items()
    assert job_policy["spec"]["egress"] == broker_policy["spec"]["egress"]
    assert "ingress" not in job_policy["spec"]


def test_no_job_no_job_network_policy() -> None:
    docs = _render(*_NO_SWEEP, *_NO_OFFBOARDING)
    assert not [name for (kind, name) in docs if kind == "CronJob"]
    assert _JOB_POLICY not in docs


@pytest.mark.parametrize(
    ("sets", "values", "cronjob"),
    [
        (_ROLLUP, _BASE_VALUES, _ROLLUP_JOB),
        ((), _CREDMON_VALUES, _CREDMON_JOB),
        ((), _BASE_VALUES, _SWEEP_JOB),
        (_OFFBOARDING, _BASE_VALUES, _OFFBOARDING_JOB),
    ],
    ids=["usage-rollup", "credmon-sync", "token-sweep", "offboarding-sweep"],
)
def test_each_job_runs_once_at_a_time_in_utc(
    sets: tuple[str, ...], values: Path, cronjob: tuple[str, str]
) -> None:
    spec = _render(*sets, values=values)[cronjob]["spec"]
    assert spec["concurrencyPolicy"] == "Forbid"
    assert spec["timeZone"] == "Etc/UTC"


# --- usage rollup --------------------------------------------------------------


def test_the_rollup_job_runs_the_rollup_command_on_its_schedule() -> None:
    cronjob = _render(*_ROLLUP)[_ROLLUP_JOB]

    assert cronjob["spec"]["schedule"] == "30 0 * * *"
    container = _container(cronjob)
    assert "command" not in container
    assert container["args"] == ["af-mcp-broker", "usage", "rollup"]
    assert _env(container)["POSTGRES_DSN"] == {
        "secretKeyRef": {"name": "example-dsn", "key": "uri"}
    }
    # The job pod's one pool is sized like a replica's (issue #670).
    assert _env(container)["POSTGRES_POOL_MAX_SIZE"] == "10"


def test_the_rollup_schedule_is_configurable() -> None:
    cronjob = _render(*_ROLLUP, "broker.usage.rollupSchedule=5 */6 * * *")[_ROLLUP_JOB]
    assert cronjob["spec"]["schedule"] == "5 */6 * * *"


@pytest.mark.parametrize(
    "sets",
    [
        (*_POSTGRES, "broker.usage.backend=in_memory"),
        (*_ROLLUP, "broker.usage.retentionDays=0"),
    ],
    ids=["in-memory", "retention-off"],
)
def test_no_rollup_job_without_rows_to_roll_up(sets: tuple[str, ...]) -> None:
    assert _ROLLUP_JOB not in _render(*sets)


def test_the_rollup_interval_is_no_longer_a_setting() -> None:
    docs = _render(*_ROLLUP)
    [broker] = docs[("Deployment", "af-mcp-platform-broker")]["spec"]["template"][
        "spec"
    ]["containers"]
    assert "USAGE_ROLLUP_INTERVAL_SECONDS" not in _env(broker)

    result = _helm_template(_BASE_VALUES, "broker.usage.rollupIntervalSeconds=3600")
    assert result.returncode != 0
    assert "rollupIntervalSeconds" in result.stderr


# --- credmon sync --------------------------------------------------------------


def test_the_credmon_job_runs_the_sync_command_with_the_storer_s_files() -> None:
    docs = _render(values=_CREDMON_VALUES)
    cronjob = docs[_CREDMON_JOB]
    broker_pod = docs[("Deployment", "af-mcp-platform-broker")]["spec"]["template"][
        "spec"
    ]
    [broker] = broker_pod["containers"]
    container = _container(cronjob)
    pod = _pod(cronjob)["spec"]

    assert cronjob["spec"]["schedule"] == "0 */4 * * *"
    assert container["args"] == ["af-mcp-broker", "credmon", "sync"]
    env = _env(container)
    assert env["CREDMON_ENABLED"] == "true"
    assert env["CREDMON_HTCONDOR_API_TOKEN_FILE"] == "/etc/af-mcp/credmon/token"
    # Top tokens are broker identity tokens: the job signs them.
    assert env["BROKER_SIGNING_KEY_FILE"] == _env(broker)["BROKER_SIGNING_KEY_FILE"]
    assert env["BROKER_TOKEN_ISSUER"] == _env(broker)["BROKER_TOKEN_ISSUER"]
    assert container["volumeMounts"] == broker["volumeMounts"]
    assert pod["volumes"] == broker_pod["volumes"]


def test_the_credmon_schedule_is_configurable() -> None:
    docs = _render("broker.credmon.syncSchedule=0 */2 * * *", values=_CREDMON_VALUES)
    assert docs[_CREDMON_JOB]["spec"]["schedule"] == "0 */2 * * *"


def test_no_credmon_job_while_credmon_is_off() -> None:
    assert _CREDMON_JOB not in _render()


# --- token sweep ---------------------------------------------------------------


def test_the_sweep_job_runs_the_sweep_command_through_the_job_helper() -> None:
    docs = _render("tokenSweep.graceSeconds=3600")
    cronjob = docs[_SWEEP_JOB]
    container = _container(cronjob)

    assert cronjob["spec"]["schedule"] == "17 3 * * *"
    assert cronjob["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"] == 300
    assert "command" not in container
    assert container["args"] == ["af-mcp-broker", "token", "sweep"]
    assert _env(container)["TOKEN_SWEEP_GRACE_SECONDS"] == "3600"


# --- offboarding sweep ---------------------------------------------------------


def test_the_offboarding_job_runs_a_daily_dry_run_by_default() -> None:
    cronjob = _render(*_OFFBOARDING)[_OFFBOARDING_JOB]
    container = _container(cronjob)

    assert cronjob["spec"]["schedule"] == "47 3 * * *"
    assert "command" not in container
    assert container["args"] == ["af-mcp-broker", "offboarding", "sweep"]
    env = _env(container)
    assert env["OFFBOARDING_DRY_RUN"] == "true"
    assert env["OFFBOARDING_GRACE_DAYS"] == "14"


def test_the_offboarding_values_reach_the_job() -> None:
    cronjob = _render(
        *_OFFBOARDING,
        "broker.offboarding.dryRun=false",
        "broker.offboarding.graceDays=30",
        "broker.offboarding.schedule=5 2 * * 1",
    )[_OFFBOARDING_JOB]
    env = _env(_container(cronjob))

    assert cronjob["spec"]["schedule"] == "5 2 * * 1"
    assert env["OFFBOARDING_DRY_RUN"] == "false"
    assert env["OFFBOARDING_GRACE_DAYS"] == "30"


def test_no_offboarding_job_by_default() -> None:
    assert _OFFBOARDING_JOB not in _render(values=_MINIMAL_VALUES)


@pytest.mark.parametrize(
    "graceDays", ["-1", "fourteen"], ids=["negative", "not-a-number"]
)
def test_the_offboarding_grace_must_be_a_whole_number_of_days(graceDays: str) -> None:
    result = _helm_template(
        _BASE_VALUES, *_OFFBOARDING, f"broker.offboarding.graceDays={graceDays}"
    )
    assert result.returncode != 0
    assert "graceDays" in result.stderr


# --- what each job's pod carries ------------------------------------------------

# Every Secret-backed setting the broker can carry, on top of the CI values'
# Keycloak admin client, oauth21-direct client secret, state key, shared state
# URL and token-mint client: a notification channel's webhook and the OTLP
# collector's headers.
_EVERY_SECRET = (
    *_POSTGRES,
    "broker.notifications.channels[0].name=slack-ops",
    "broker.notifications.channels[0].type=slack",
    "broker.notifications.channels[0].webhookSecret.name=af-notify",
    "broker.notifications.channels[0].webhookSecret.key=slack-ops",
    "broker.tracing.enabled=true",
    "broker.otlp.endpoint=https://otlp.example.com",
    "broker.otlp.headers.existingSecret.name=otlp-headers",
    "broker.env.LOG_LEVEL=debug",
)
_PLACEHOLDER_DSN = "postgresql://broker@postgres.example.com/af"


def _parse_settings(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Parse a job container's rendered *env* the way its ``Settings()`` does, each Secret read as a placeholder."""
    values = {
        name: value
        if isinstance(value, str)
        else (_PLACEHOLDER_DSN if name == "POSTGRES_DSN" else "placeholder")
        for name, value in env.items()
    }
    _clear_settings_env(monkeypatch, values)
    return Settings(_env_file=None)


def test_the_rollup_job_gets_only_the_usage_store_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rollup reads the Postgres usage store and nothing else: no other Secret reaches its pod."""
    env = _env(_container(_render(*_ROLLUP, *_EVERY_SECRET)[_ROLLUP_JOB]))

    assert set(env) == {
        "USAGE_STORE_BACKEND",
        "USAGE_RETENTION_DAYS",
        "POSTGRES_DSN",
        "POSTGRES_POOL_MAX_SIZE",
        "LOG_LEVEL",
    }
    settings = _parse_settings(env, monkeypatch)
    assert settings.usage_store_backend == "postgres"
    assert settings.postgres is not None


def test_the_sweep_job_gets_only_the_vault_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sweep reads the Vault token registry and nothing else: no Secret reaches its pod."""
    env = _env(
        _container(_render("tokenSweep.graceSeconds=3600", *_EVERY_SECRET)[_SWEEP_JOB])
    )

    assert set(env) == {
        "TOKEN_REGISTRY_BACKEND",
        "VAULT_ADDR",
        "VAULT_AUTH_MOUNT",
        "VAULT_AUTH_ROLE",
        "VAULT_KV_MOUNT",
        "VAULT_KV_ROOT",
        "TOKEN_SWEEP_GRACE_SECONDS",
        "LOG_LEVEL",
    }
    settings = _parse_settings(env, monkeypatch)
    assert settings.token_registry_backend == "vault"
    assert settings.vault_addr == "https://vault.example.com"


_DAILY_JOB = ("CronJob", "af-mcp-platform-broker-daily-report")
# Credmon on over the CI values' identity providers (keycloak-brokered,
# oauth21-direct public and confidential, broker-issued, krb5-token, x509),
# so the job's env is checked against every entry type.
_CREDMON_ON = (
    "broker.credmon.enabled=true",
    "broker.credmon.htcondorApiUrl=https://htcondor-api.example.com",
    "broker.credmon.userDomain=example.org",
    "broker.credmon.existingHtcondorApiTokenSecret=credmon-token",
)
_DAILY_ON = (
    "broker.reports.daily.enabled=true",
    "broker.reports.daily.channels[0]=slack-ops",
)
# Settings the jobs read only when set, set here so each check sees them.
_OPTIONAL = (
    "broker.builtinServiceName=gateway-example",
    "broker.oidc.internalUrl=https://keycloak-internal.example.com/realms/example",
)
# What the broker's settings say about Vault, so a job's Settings decide
# whether Vault is used (Settings.uses_vault) as the replicas' do, for the
# stores the jobs read. MAINTENANCE_MODE_BACKEND is the daily report's alone.
_VAULT_USE = {
    "IDENTITY_PROVIDERS",
    "TOKEN_STORE_BACKEND",
    "TOKEN_REGISTRY_BACKEND",
    "PRINCIPAL_CACHE_BACKEND",
    "VAULT_ADDR",
    "VAULT_AUTH_MOUNT",
    "VAULT_AUTH_ROLE",
    "VAULT_KV_MOUNT",
    "VAULT_KV_ROOT",
}
# The Keycloak directory the broker resolves a user's groups, POSIX identity
# and display name from.
_DIRECTORY = {
    "OIDC_ISSUER",
    "OIDC_INTERNAL_URL",
    "KEYCLOAK_ADMIN_CLIENT_ID",
    "KEYCLOAK_ADMIN_CLIENT_SECRET",
    "POSIX_UID_ATTRIBUTE",
    "POSIX_GID_ATTRIBUTE",
    "POSIX_UNIXNAME_ATTRIBUTE",
    "PRINCIPAL_DIRECTORY_GROUP_FULL_PATH",
    "DISPLAY_NAME_ATTRIBUTES",
}
_CREDMON = {
    "CREDMON_ENABLED",
    "CREDMON_HTCONDOR_API_URL",
    "CREDMON_USER_DOMAIN",
    "CREDMON_HTCONDOR_API_TOKEN_FILE",
}
# Secrets only the replicas read: the linking flows' and the notification
# deliveries'.
_SERVER_ONLY = {
    "BROKER_STATE_KEY",
    "OAUTH21_CLIENT_SECRET_JUPYTERHUB_EXAMPLE",
    "NOTIFICATION_WEBHOOK_URL_SLACK_OPS",
    "OTEL_EXPORTER_OTLP_HEADERS",
}


def test_the_credmon_job_gets_only_what_the_storer_reads() -> None:
    """Issue #753: the storer reads Vault, the directory, the credmon kinds' identity providers and the signing key; no other Secret reaches its pod."""
    docs = _render(*_CREDMON_ON, *_DAILY_ON, *_EVERY_SECRET, *_OPTIONAL)
    env = _env(_container(docs[_CREDMON_JOB]))

    assert set(env) == {
        *_VAULT_USE,
        *_DIRECTORY,
        *_CREDMON,
        "BUILTIN_SERVICE_NAME",
        "ACCESS_GROUPS",
        "BROKER_SIGNING_KEY_FILE",
        "BROKER_ADDITIONAL_PUBLIC_KEYS_DIR",
        "BROKER_TOKEN_ISSUER",
        "BROKER_TOKEN_TTL_SECONDS",
        "LOG_LEVEL",
    }
    broker_env = _env(_broker_container(docs))
    assert set(broker_env) >= _SERVER_ONLY
    assert {name: broker_env[name] for name in env} == env


@pytest.mark.parametrize(
    ("sets", "extra"),
    [
        ((), set()),
        (("broker.reports.daily.includeUsers=true",), _DIRECTORY),
        (_CREDMON_ON, _CREDMON),
    ],
    ids=["default", "include-users", "credmon"],
)
def test_the_daily_report_job_gets_only_what_the_report_reads(
    sets: tuple[str, ...], extra: set[str]
) -> None:
    """Issue #753: the report reads the platform database, the shared state store, the store backends and the channels it enqueues to, never a channel's credential; the directory only to name users, and the credmon status only with credmon on."""
    docs = _render(*_DAILY_ON, *_EVERY_SECRET, *_OPTIONAL, *sets)
    env = _env(_container(docs[_DAILY_JOB]))

    assert set(env) == {
        *_VAULT_USE,
        *extra,
        "REPORT_DAILY_CHANNELS",
        "REPORT_DAILY_INCLUDE_USERS",
        "REPORT_GATEWAY_HOST",
        "NOTIFICATION_CHANNELS",
        "POSTGRES_DSN",
        "POSTGRES_POOL_MAX_SIZE",
        "USAGE_STORE_BACKEND",
        "FEEDBACK_ENABLED",
        "MAINTENANCE_MODE_BACKEND",
        "MAINTENANCE_MODE_CACHE_TTL_SECONDS",
        "SHARED_STATE_URL",
        "SHARED_STATE_KEY_PREFIX",
        "BUILTIN_SERVICE_NAME",
        "LOG_LEVEL",
    }
    broker_env = _env(_broker_container(docs))
    assert {name: broker_env[name] for name in env} == env


def test_the_offboarding_job_gets_only_what_the_sweep_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #751: the stores, the directory and what revoking an oauth21-direct link sends; no other Secret reaches its pod."""
    docs = _render(*_OFFBOARDING, *_EVERY_SECRET, *_OPTIONAL)
    env = _env(_container(docs[_OFFBOARDING_JOB]))

    assert set(env) == {
        *_VAULT_USE,
        *_DIRECTORY,
        "BUILTIN_SERVICE_NAME",
        # Who has left.
        "ACCESS_GROUPS",
        # What revoking an oauth21-direct link sends.
        "OAUTH21_CLIENT_ID",
        "OAUTH21_CLIENT_SECRET_JUPYTERHUB_EXAMPLE",
        # The sweep itself.
        "OFFBOARDING_GRACE_DAYS",
        "OFFBOARDING_DRY_RUN",
        "LOG_LEVEL",
    }
    # Every setting but the sweep's own is the replicas' value.
    shared = {
        name: value
        for name, value in env.items()
        if not name.startswith("OFFBOARDING_")
    }
    broker_env = _env(_broker_container(docs))
    assert {name: broker_env[name] for name in shared} == shared
    settings = _parse_settings(env, monkeypatch)
    assert settings.vault is not None
    assert settings.access_groups == ["/example/af", "/example/ops"]
    assert settings.offboarding_dry_run is True


@pytest.mark.parametrize("backend", ["in-memory", "vault", "postgres"])
@pytest.mark.parametrize(
    "job", [_CREDMON_JOB, _DAILY_JOB, _OFFBOARDING_JOB], ids=lambda job: job[1]
)
def test_each_job_s_settings_load_whatever_the_maintenance_mode_backend(
    job: tuple[str, str], backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job that gets a store selector must get what that store needs at Settings load: MAINTENANCE_MODE_BACKEND=postgres without POSTGRES_DSN refuses to start."""
    docs = _render(
        *_CREDMON_ON,
        *_DAILY_ON,
        *_OFFBOARDING,
        *_EVERY_SECRET,
        f"broker.maintenanceMode.backend={backend}",
    )
    env = _env(_container(docs[job]))

    _parse_settings(env, monkeypatch)


def test_the_offboarding_job_mounts_the_service_account_token() -> None:
    pod = _pod(_render(*_OFFBOARDING)[_OFFBOARDING_JOB])["spec"]

    assert pod["automountServiceAccountToken"] is True


_CREDMON_IDENTITY_PROVIDERS = yaml.safe_load(_CREDMON_VALUES.read_text())["broker"][
    "identityProviders"
]


def _broker_container(docs: dict[tuple[str, str], Any]) -> dict[str, Any]:
    deployment = docs[("Deployment", "af-mcp-platform-broker")]
    [broker] = deployment["spec"]["template"]["spec"]["containers"]
    return broker


def _job_settings_env(
    docs: dict[tuple[str, str], Any], cronjob: tuple[str, str], tmp_path: Path
) -> dict[str, str]:
    """A job's rendered env as its pod sees it: each Secret a placeholder, and the policy and service registry its ConfigMaps mount."""
    env = {
        name: value if isinstance(value, str) else "placeholder"
        for name, value in _env(_container(docs[cronjob])).items()
    }
    for name, key in (("POLICY_FILE", "policy"), ("SERVICES_FILE", "services")):
        configmap = docs[("ConfigMap", f"af-mcp-platform-{key}")]
        path = tmp_path / f"{key}.yaml"
        path.write_text(configmap["data"][f"{key}.yaml"])
        env[name] = str(path)
    return env


async def test_the_credmon_job_runs_with_exactly_its_rendered_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    broker_signing_key_file: Path,
    sa_token_path: Path,
) -> None:
    """Nothing the storer needs was left out of its env: one cycle runs to success on it alone, Vault a FakeVault."""
    # The credmon CI values, a configuration the broker boots with, plus an
    # entry of each type whose settings only the replicas read.
    overlay = tmp_path / "server-only-entries.yaml"
    overlay.write_text(
        yaml.safe_dump(
            {
                "broker": {
                    "publicOrigin": "https://mcp.example.com",
                    "oauth21": {"existingStateKeySecret": "state-key"},
                    "identityProviders": [
                        *_CREDMON_IDENTITY_PROVIDERS,
                        {
                            "type": "keycloak-brokered",
                            "alias": "idp-oidc-example",
                            "targets": [],
                        },
                        {
                            "type": "oauth21-direct",
                            "alias": "jupyterhub-example",
                            "targets": [],
                            "authorizationEndpoint": "https://hub.example.com/authorize",
                            "tokenEndpoint": "https://hub.example.com/token",
                            "issuer": "https://hub.example.com",
                            "clientId": "service-af-mcp-platform",
                            "existingClientSecretSecret": "hub-client-secret",
                        },
                    ],
                }
            }
        )
    )
    docs = _render(*_EVERY_SECRET, values=_CREDMON_VALUES, overlay=overlay)
    env = _job_settings_env(docs, _CREDMON_JOB, tmp_path)
    # The files the pod mounts, here on local paths.
    token_file = tmp_path / "credmon-token"
    token_file.write_text("storer-idtoken\n")
    public_keys = tmp_path / "public-keys"
    public_keys.mkdir()
    mounted = {
        "BROKER_SIGNING_KEY_FILE": str(broker_signing_key_file),
        "BROKER_ADDITIONAL_PUBLIC_KEYS_DIR": str(public_keys),
        "CREDMON_HTCONDOR_API_TOKEN_FILE": str(token_file),
    }
    # Only a path the job's env names moves; the service account token is
    # at Kubernetes' default path, which no env var names.
    env |= {name: path for name, path in mounted.items() if name in env}
    env["VAULT_SA_TOKEN_PATH"] = str(sa_token_path)
    _clear_settings_env(monkeypatch, env)
    fake = FakeVault()

    def _client(stack: AsyncExitStack) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(fake.handle))

    monkeypatch.setattr(credmon_job, "build_http_client", _client)

    assert await run_credmon_sync(Settings(_env_file=None)) == 0
    assert fake.entries["mcp/credmon/status"]["data"]["outcome"] == "success"


async def test_the_daily_report_job_runs_with_exactly_its_rendered_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    postgres_dsn: str,
    shared_state_url: str,
) -> None:
    """Nothing the report reads was left out of its env: it enqueues with every section available on it alone."""
    docs = _render(
        *_DAILY_ON,
        *_EVERY_SECRET,
        "broker.usage.backend=postgres",
        "broker.maintenanceMode.backend=postgres",
    )
    env = _job_settings_env(docs, _DAILY_JOB, tmp_path)
    # The test's own database and store stand in for the Secrets' values.
    stand_ins = {
        "POSTGRES_DSN": postgres_dsn,
        "SHARED_STATE_URL": shared_state_url,
        "SHARED_STATE_KEY_PREFIX": f"{tmp_path.name}:",
    }
    env |= {name: value for name, value in stand_ins.items() if name in env}
    _clear_settings_env(monkeypatch, env)

    with structlog.testing.capture_logs() as logs:
        code = await run_daily_report(
            Settings(_env_file=None),
            force=True,
            now=datetime(2031, 1, 1, 15, 0, tzinfo=UTC),
        )

    assert code == 0
    [enqueued] = [e for e in logs if e["event"] == "report.daily.enqueued"]
    assert enqueued["channels"] == ["slack-ops"]
    assert enqueued["unavailable"] == []


_BASE_IDENTITY_PROVIDERS = yaml.safe_load(_BASE_VALUES.read_text())["broker"][
    "identityProviders"
]
_KEYCLOAK_ADMIN = "https://keycloak.example.com/admin/realms/example"


async def test_the_offboarding_job_runs_with_exactly_its_rendered_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sa_token_path: Path
) -> None:
    """Nothing the sweep needs was left out of its env: it revokes a departed user's oauth21-direct links, public and confidential, on it alone."""
    # The CI values' oauth21-direct entries, each given a revocation endpoint:
    # rucio-mcp-example is a public client named by the broker's CIMD URL,
    # jupyterhub-example a confidential client with its own client_id.
    revocation = {
        "rucio-mcp-example": "https://rucio-mcp.example.com/revoke",
        "jupyterhub-example": "https://jupyterhub.example.com/hub/api/oauth2/revoke",
    }
    overlay = tmp_path / "revocation-endpoints.yaml"
    overlay.write_text(
        yaml.safe_dump(
            {
                "broker": {
                    "identityProviders": [
                        entry | {"revocationEndpoint": revocation[entry["alias"]]}
                        if entry["alias"] in revocation
                        else entry
                        for entry in _BASE_IDENTITY_PROVIDERS
                    ]
                }
            }
        )
    )
    docs = _render(
        *_OFFBOARDING,
        *_EVERY_SECRET,
        "broker.offboarding.dryRun=false",
        "broker.offboarding.graceDays=0",
        overlay=overlay,
    )
    env = _job_settings_env(docs, _OFFBOARDING_JOB, tmp_path)
    env["VAULT_SA_TOKEN_PATH"] = str(sa_token_path)
    _clear_settings_env(monkeypatch, env)
    fake = FakeVault()
    revoked: list[tuple[str, dict[str, str]]] = []

    def _handle(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url in revocation.values():
            revoked.append((url, dict(httpx2.QueryParams(request.content.decode()))))
            return httpx2.Response(200, request=request)
        if url.endswith("/protocol/openid-connect/token"):
            return httpx2.Response(
                200,
                json={"access_token": "admin-placeholder", "expires_in": 300},
                request=request,
            )
        if url.startswith(f"{_KEYCLOAK_ADMIN}/users/"):
            subject = url.removeprefix(f"{_KEYCLOAK_ADMIN}/users/")
            user = {"id": subject, "enabled": False, "email": ""}
            return httpx2.Response(200, json=user, request=request)
        return fake.handle(request)

    def _client(stack: AsyncExitStack) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(_handle))

    monkeypatch.setattr(offboarding_job, "build_http_client", _client)
    vault_kv = make_vault_kv(fake, sa_token_path)
    for alias in revocation:
        await seed_oauth21_link(vault_kv, "sub-leaver", alias)

    assert await run_offboarding_sweep(Settings(_env_file=None)) == 0
    assert sorted(revoked) == [
        (
            revocation["jupyterhub-example"],
            {
                "token": "refresh-placeholder",
                "token_type_hint": "refresh_token",
                "client_id": "service-af-mcp-platform",
                "client_secret": "placeholder",
            },
        ),
        (
            revocation["rucio-mcp-example"],
            {
                "token": "refresh-placeholder",
                "token_type_hint": "refresh_token",
                "client_id": "https://mcp.example.com/.well-known/cimd",
            },
        ),
    ]


@pytest.mark.parametrize(
    ("sets", "cronjob", "mounted"),
    [
        (_ROLLUP, _ROLLUP_JOB, False),
        ((), _SWEEP_JOB, True),
    ],
    ids=["usage-rollup", "token-sweep"],
)
def test_a_job_mounts_the_service_account_token_only_for_vault(
    sets: tuple[str, ...], cronjob: tuple[str, str], mounted: bool
) -> None:
    """Vault's Kubernetes auth is the one reader of the token; the rollup never talks to Vault."""
    pod = _pod(_render(*sets)[cronjob])["spec"]

    assert pod["automountServiceAccountToken"] is mounted


def test_the_credmon_job_mounts_the_service_account_token() -> None:
    pod = _pod(_render(values=_CREDMON_VALUES)[_CREDMON_JOB])["spec"]

    assert pod["automountServiceAccountToken"] is True


@pytest.mark.parametrize(
    ("values", "mounted"),
    [(_BASE_VALUES, True), (_MINIMAL_VALUES, False)],
    ids=["vault", "no-vault"],
)
def test_the_broker_mounts_the_service_account_token_only_for_vault(
    values: Path, mounted: bool
) -> None:
    docs = _render(values=values)
    pod = docs[("Deployment", "af-mcp-platform-broker")]["spec"]["template"]["spec"]

    assert pod["automountServiceAccountToken"] is mounted
