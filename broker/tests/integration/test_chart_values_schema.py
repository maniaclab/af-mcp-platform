"""``values.schema.json`` rejects bad chart values before any template renders.

Each file in ``data/chart_values_schema`` is a deliberately bad overlay on
``ci/test-values.yaml``. The chart is rendered live with ``helm`` (a
dev-environment dependency) and must refuse it, naming the offending keys.
Helm's wording for a schema violation differs between releases, so the
assertions match key names, not sentences.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CHART = _REPO_ROOT / "charts" / "af-mcp-platform"
_BASE_VALUES = _CHART / "ci" / "test-values.yaml"
_EXAMPLES = _CHART / "examples"
_BAD_VALUES = Path(__file__).resolve().parents[1] / "data" / "chart_values_schema"


def _helm_template(
    *overlays: Path,
    sets: tuple[str, ...] = (),
    set_jsons: tuple[str, ...] = (),
    base: Path = _BASE_VALUES,
) -> subprocess.CompletedProcess[str]:
    """Render the chart over *base* (the CI values by default) plus *overlays*, ``--set`` *sets* and ``--set-json`` *set_jsons*; never raises on failure."""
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
        str(base),
    ]
    for overlay in overlays:
        command += ["-f", str(overlay)]
    for assignment in sets:
        command += ["--set", assignment]
    for assignment in set_jsons:
        command += ["--set-json", assignment]
    return subprocess.run(command, check=False, capture_output=True, text=True)


@pytest.mark.parametrize(
    ("overlay", "fragments"),
    [
        ("typo-key", ["keycloakAdmn"]),
        ("wrong-type", ["replicaCount"]),
        ("access-groups-empty-entry", ["accessGroups"]),
        ("access-groups-comma-entry", ["accessGroups"]),
        ("access-groups-not-a-list", ["accessGroups"]),
        ("access-groups-empty", ["accessGroups", "openToAllUsers"]),
        ("open-to-all-with-groups", ["accessGroups"]),
        ("token-service-plain-http", ["serviceUrl"]),
        ("image-digest-malformed", ["digest"]),
        ("bad-backend", ["tokenRegistry", "backend"]),
        ("empty-services", ["aggregator", "services"]),
        ("empty-policy", ["entitlements", "group_permissions"]),
        ("service-typo", ["requried_permission"]),
        ("x509-without-service-url", ["serviceUrl"]),
        ("x509-without-voms", ["voms"]),
        ("identity-provider-alias-pattern", ["alias"]),
        ("hosts-empty", ["hosts", "mcp", "portal"]),
        ("removed-ingress-hosts", ["mcpHost", "portalHost"]),
        ("missing-required", ["issuer", "clientId", "brokerOrigin"]),
        (
            "keycloak-admin-unset",
            ["keycloakAdmin", "clientId", "existingClientSecretSecret"],
        ),
        ("replicas-without-shared-state", ["sharedState"]),
        ("several-errors", ["keycloakAdmn", "replicaCount", "services"]),
    ],
)
def test_bad_values_are_rejected_by_the_schema(
    overlay: str, fragments: list[str]
) -> None:
    result = _helm_template(_BAD_VALUES / f"{overlay}.yaml")

    assert result.returncode != 0
    assert "values don't meet the specifications of the schema" in result.stderr
    for fragment in fragments:
        assert fragment in result.stderr


def test_open_to_all_users_renders_without_access_groups() -> None:
    """The explicit opt-in admits every realm user: the broker gets no ACCESS_GROUPS."""
    result = _helm_template(
        sets=("broker.openToAllUsers=true",), set_jsons=("broker.accessGroups=[]",)
    )

    assert result.returncode == 0, result.stderr
    assert "ACCESS_GROUPS" not in result.stdout


def test_plain_http_token_service_renders_when_acknowledged() -> None:
    result = _helm_template(
        _BAD_VALUES / "token-service-plain-http.yaml",
        sets=("broker.tokenServices.allowPlaintextHttp=true",),
    )

    assert result.returncode == 0, result.stderr
    assert "http://krb5-token-service.example.svc.cluster.local:8080" in result.stdout


_DIGEST = "sha256:" + "0123456789abcdef" * 4


@pytest.mark.parametrize("component", ["broker", "portal"])
def test_an_image_digest_replaces_the_tag(component: str) -> None:
    result = _helm_template(sets=(f"image.{component}.digest={_DIGEST}",))

    assert result.returncode == 0, result.stderr
    image = f"ghcr.io/maniaclab/af-mcp-platform-{component}"
    assert f'image: "{image}@{_DIGEST}"' in result.stdout
    assert f'image: "{image}:sha-test"' not in result.stdout


def test_the_removed_admin_group_is_unknown_to_the_schema() -> None:
    """Admin access is the admin permission in broker.entitlements; a leftover broker.adminGroup fails the install instead of granting nothing."""
    result = _helm_template(sets=("broker.adminGroup=/example/admins",))

    assert result.returncode != 0
    assert "additional properties 'adminGroup' not allowed" in result.stderr


@pytest.mark.parametrize("key", ["endpoint", "networkPolicy"])
def test_removed_tracing_keys_are_unknown_to_the_schema(key: str) -> None:
    result = _helm_template(sets=(f"broker.tracing.{key}=x",))

    assert result.returncode != 0
    assert "values don't meet the specifications of the schema" in result.stderr
    assert f"additional properties '{key}' not allowed" in result.stderr


def test_facility_url_is_rendered_into_the_portal_config() -> None:
    result = _helm_template(
        sets=("portal.branding.facilityUrl=https://af.example.org/",)
    )

    assert result.returncode == 0, result.stderr
    assert '"facilityUrl": "https://af.example.org/"' in result.stdout


def test_facility_url_defaults_to_empty() -> None:
    result = _helm_template()

    assert result.returncode == 0, result.stderr
    assert '"facilityUrl": ""' in result.stdout


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "data:text/html,x",
        "ftp://af.example.org",
        "af.example.org",
    ],
)
def test_facility_url_must_be_an_http_url(url: str) -> None:
    result = _helm_template(set_jsons=(f'portal.branding.facilityUrl="{url}"',))

    assert result.returncode != 0
    assert "values don't meet the specifications of the schema" in result.stderr
    assert "facilityUrl" in result.stderr


@pytest.mark.parametrize(
    "url", ["", "https://support.example.org/help", "mailto:support@example.org"]
)
def test_support_contact_reaches_the_broker_and_the_portal(url: str) -> None:
    """``support.name``/``support.url`` render as the broker's SUPPORT_NAME/SUPPORT_URL and the portal config's ``support`` block (issue #556)."""
    result = _helm_template(
        set_jsons=('support.name="AF support"', f'support.url="{url}"')
    )

    assert result.returncode == 0, result.stderr
    env = _broker_env(result.stdout)
    assert env["SUPPORT_NAME"]["value"] == "AF support"
    assert env["SUPPORT_URL"]["value"] == url
    assert re.search(
        rf'"support": \{{\n\s+"name": "AF support",\n\s+"url": "{re.escape(url)}"\n\s+\}}',
        result.stdout,
    ), result.stdout


def test_support_contact_defaults_to_empty() -> None:
    result = _helm_template()

    assert result.returncode == 0, result.stderr
    env = _broker_env(result.stdout)
    assert env["SUPPORT_NAME"]["value"] == ""
    assert env["SUPPORT_URL"]["value"] == ""
    assert re.search(
        r'"support": \{\n\s+"name": "",\n\s+"url": ""\n\s+\}', result.stdout
    ), result.stdout


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "http://support.example.org",
        "support.example.org",
        "mailto:",
    ],
)
def test_support_url_must_be_https_or_mailto(url: str) -> None:
    result = _helm_template(set_jsons=(f'support.url="{url}"',))

    assert result.returncode != 0
    assert "values don't meet the specifications of the schema" in result.stderr
    assert "url" in result.stderr


def test_usage_retention_zero_keeps_raw_rows_forever() -> None:
    """``retentionDays: 0`` is the broker's documented "keep raw rows forever" (usage_retention_days ge=0), so the schema accepts it."""
    result = _helm_template(set_jsons=("broker.usage.retentionDays=0",))

    assert result.returncode == 0, result.stderr
    assert re.search(r'name: USAGE_RETENTION_DAYS\n\s+value: "0"\n', result.stdout)


def test_usage_retention_days_rejects_a_negative_value() -> None:
    result = _helm_template(set_jsons=("broker.usage.retentionDays=-1",))

    assert result.returncode != 0
    assert "values don't meet the specifications of the schema" in result.stderr
    assert "retentionDays" in result.stderr


def test_base_values_pass_the_schema() -> None:
    result = _helm_template()

    assert result.returncode == 0, result.stderr


def test_ingress_disabled_still_renders_from_the_hosts() -> None:
    result = _helm_template(sets=("ingress.enabled=false",))

    assert result.returncode == 0, result.stderr
    assert "kind: Ingress" not in result.stdout


@pytest.mark.parametrize("key", ["mcp", "portal"])
def test_hosts_are_required(key: str) -> None:
    result = _render_minimal(f"hosts.{key}=")

    _assert_rejected_naming(result, ["hosts", key])


def test_missing_hosts_are_rejected() -> None:
    result = _render_minimal("hosts=null")

    _assert_rejected_naming(result, ["hosts"])


def test_default_render_carries_no_facility_content() -> None:
    # Template comments may cite an example; the rendered values must not.
    rendered = "\n".join(
        line
        for line in _helm_template().stdout.lower().splitlines()
        if not line.lstrip().startswith("#")
    )

    for facility_marker in ("uchicago", "letsencrypt", "mwt2"):
        assert facility_marker not in rendered


@pytest.mark.parametrize(
    "kind", ["kind: ServiceMonitor", "grafana_dashboard", "cert-manager.io"]
)
def test_optional_integrations_are_opt_in(kind: str) -> None:
    assert kind not in _helm_template().stdout


def test_tls_secret_names_derive_from_the_release() -> None:
    rendered = _helm_template().stdout

    assert 'secretName: "af-mcp-platform-mcp-tls"' in rendered
    assert 'secretName: "af-mcp-platform-portal-tls"' in rendered


def test_example_values_render_a_complete_deployment() -> None:
    result = _helm_template(_EXAMPLES / "example-values.yaml")

    assert result.returncode == 0, result.stderr
    for expected in (
        "kind: ServiceMonitor",
        "grafana_dashboard",
        "mcp.af.example.org",
        "cert-manager.io/cluster-issuer",
        "kind: NetworkPolicy",
        "192.0.2.0/24",
        "2001:db8::/32",
        "198.51.100.0/24",
    ):
        assert expected in result.stdout


_MINIMAL_BASE = _BAD_VALUES / "minimal-base.yaml"
_VAULT_CONNECTION = (
    "broker.oauth21.tokenStore.vault.addr=https://vault.example.com",
    "broker.oauth21.tokenStore.vault.authRole=example-role",
    "broker.vault.kvRoot=mcp",
)
_SIGNING_KEY = ("broker.identityToken.existingSigningKeySecret=example-signing-key",)
_STATE_KEY = ("broker.oauth21.existingStateKeySecret=example-state-key",)
_PUBLIC_ORIGIN = ("broker.publicOrigin=https://mcp.example.com",)
_POSTGRES = (
    "broker.postgres.existingSecret.name=example-dsn",
    "broker.postgres.networkPolicy.podSelector.app=postgres",
)
_X509_PROVIDER = (
    '[{"type": "x509", "alias": "x509-example", "serviceUrl": '
    '"https://voms.example.com", "voms": "example"}]'
)
_KRB5_PROVIDER = (
    '[{"type": "krb5-token", "alias": "krb5-example", "serviceUrl": '
    '"https://krb5.example.com"}]'
)
_SERVICEX_PROVIDER = (
    '[{"type": "servicex-token", "alias": "servicex-example", "serviceUrl": '
    '"https://servicex.example.com"}]'
)
_BROKER_ISSUED_PROVIDER = '[{"type": "broker-issued", "alias": "af-native-example"}]'
_OAUTH21_PROVIDER = (
    '[{"type": "oauth21-direct", "alias": "rucio-example", '
    '"authorizationEndpoint": "https://rucio.example.com/authorize", '
    '"tokenEndpoint": "https://rucio.example.com/token", '
    '"issuer": "https://rucio.example.com"}]'
)


def _render_minimal(
    *sets: str, set_jsons: tuple[str, ...] = ()
) -> subprocess.CompletedProcess[str]:
    return _helm_template(sets=sets, set_jsons=set_jsons, base=_MINIMAL_BASE)


def test_minimal_values_pass_the_schema() -> None:
    result = _render_minimal()

    assert result.returncode == 0, result.stderr


def _assert_rejected_naming(
    result: subprocess.CompletedProcess[str], fragments: list[str]
) -> None:
    assert result.returncode != 0
    for fragment in fragments:
        assert fragment in result.stderr


_VAULT_KEYS = ["tokenStore", "addr", "authRole", "kvRoot"]


@pytest.mark.parametrize(
    "selector",
    [
        "broker.oauth21.tokenStore.backend=vault",
        "broker.tokenRegistry.backend=vault",
        "broker.principalCache.backend=vault",
        "broker.maintenanceMode.backend=vault",
    ],
)
def test_vault_backend_without_connection_is_rejected(selector: str) -> None:
    _assert_rejected_naming(_render_minimal(selector), _VAULT_KEYS)


@pytest.mark.parametrize(
    "providers",
    [_X509_PROVIDER, _KRB5_PROVIDER, _SERVICEX_PROVIDER],
    ids=["x509", "krb5-token", "servicex-token"],
)
def test_vault_persisting_provider_without_connection_is_rejected(
    providers: str,
) -> None:
    result = _render_minimal(
        *_SIGNING_KEY, set_jsons=(f"broker.identityProviders={providers}",)
    )

    _assert_rejected_naming(result, _VAULT_KEYS)


def test_vault_backend_with_connection_renders() -> None:
    result = _render_minimal("broker.tokenRegistry.backend=vault", *_VAULT_CONNECTION)

    assert result.returncode == 0, result.stderr


def test_vault_connection_reports_every_missing_key_in_one_error() -> None:
    result = _render_minimal(
        "broker.tokenRegistry.backend=vault", "broker.vault.kvRoot=mcp"
    )

    _assert_rejected_naming(result, ["addr", "authRole"])
    assert "kvRoot" not in result.stderr


_DAILY_REPORT = (
    "broker.reports.daily.enabled=true",
    "broker.reports.daily.channels[0]=slack-ops",
)
_SLACK_CHANNEL = (
    'broker.notifications.channels=[{"name": "slack-ops", "type": "slack", '
    '"webhookSecret": {"name": "af-notify", "key": "slack-ops"}}]'
)

# Each feature alone: (--set assignments, --set-json assignments).
_NEEDS_POSTGRES = pytest.mark.parametrize(
    ("selector", "set_jsons"),
    [
        (("broker.usage.backend=postgres",), ()),
        (("broker.maintenanceMode.backend=postgres",), ()),
        (("broker.feedback.enabled=true",), ()),
        ((), (_SLACK_CHANNEL,)),
        (_DAILY_REPORT, (_SLACK_CHANNEL,)),
    ],
    ids=[
        "usage",
        "maintenance-mode",
        "feedback",
        "notification-channels",
        "daily-report",
    ],
)


@_NEEDS_POSTGRES
def test_a_feature_needing_postgres_without_the_platform_dsn_is_rejected(
    selector: tuple[str, ...], set_jsons: tuple[str, ...]
) -> None:
    result = _render_minimal(*selector, set_jsons=set_jsons)

    _assert_rejected_naming(result, ["postgres", "existingSecret", "name"])


@_NEEDS_POSTGRES
def test_a_feature_needing_postgres_with_the_platform_dsn_renders(
    selector: tuple[str, ...], set_jsons: tuple[str, ...]
) -> None:
    result = _render_minimal(*selector, *_POSTGRES, set_jsons=set_jsons)

    assert result.returncode == 0, result.stderr
    assert re.search(
        r"- name: POSTGRES_DSN\n\s+valueFrom:\n\s+secretKeyRef:\n"
        r'\s+name: "example-dsn"\n\s+key: "uri"\n',
        result.stdout,
    ), result.stdout


def test_the_platform_dsn_renders_whatever_the_backends() -> None:
    """Every store in-memory: the DSN still reaches the broker when its Secret is named."""
    result = _render_minimal(*_POSTGRES, "broker.postgres.existingSecret.key=dsn")

    assert result.returncode == 0, result.stderr
    assert re.search(
        r"- name: POSTGRES_DSN\n\s+valueFrom:\n\s+secretKeyRef:\n"
        r'\s+name: "example-dsn"\n\s+key: "dsn"\n',
        result.stdout,
    ), result.stdout


def test_the_pool_size_renders_beside_the_platform_dsn() -> None:
    """Issue #670: the process's one pool to the platform database grows to broker.postgres.pool.maxSize connections (POSTGRES_POOL_MAX_SIZE)."""
    result = _render_minimal(*_POSTGRES, "broker.postgres.pool.maxSize=4")

    assert result.returncode == 0, result.stderr
    assert re.search(
        r'- name: POSTGRES_POOL_MAX_SIZE\n\s+value: "4"\n', result.stdout
    ), result.stdout


def test_the_pool_size_defaults_to_ten() -> None:
    result = _render_minimal(*_POSTGRES)

    assert result.returncode == 0, result.stderr
    assert re.search(
        r'- name: POSTGRES_POOL_MAX_SIZE\n\s+value: "10"\n', result.stdout
    ), result.stdout


def test_a_pool_smaller_than_one_connection_is_rejected() -> None:
    result = _render_minimal(*_POSTGRES, set_jsons=("broker.postgres.pool.maxSize=0",))

    _assert_rejected_naming(result, ["maxSize"])


def test_no_platform_dsn_renders_without_its_secret() -> None:
    result = _render_minimal()

    assert result.returncode == 0, result.stderr
    assert "POSTGRES_DSN" not in result.stdout
    assert "POSTGRES_POOL_MAX_SIZE" not in result.stdout


@pytest.mark.parametrize(
    "removed",
    [
        "broker.usage.postgres.existingSecret.name=example-dsn",
        "broker.maintenanceMode.postgres.existingSecret.name=example-dsn",
        "broker.feedback.postgres.existingSecret.name=example-dsn",
    ],
    ids=["usage", "maintenance-mode", "feedback"],
)
def test_the_per_feature_postgres_blocks_are_rejected(removed: str) -> None:
    """They moved to broker.postgres; a leftover must not be silently ignored."""
    _assert_rejected_naming(_render_minimal(removed), ["postgres"])


def test_feedback_renders_its_submit_interval() -> None:
    result = _render_minimal(
        "broker.feedback.enabled=true",
        *_POSTGRES,
        "broker.feedback.submitIntervalSeconds=0",
    )

    assert result.returncode == 0, result.stderr
    assert re.search(
        r'- name: FEEDBACK_SUBMIT_INTERVAL_SECONDS\n\s+value: "0"\n', result.stdout
    )


def test_a_negative_feedback_submit_interval_is_rejected() -> None:
    _assert_rejected_naming(
        _render_minimal("broker.feedback.submitIntervalSeconds=-1"),
        ["submitIntervalSeconds"],
    )


_NOTIFICATION_CHANNEL = (
    '[{"name": "slack-ops", "type": "slack", '
    '"webhookSecret": {"name": "af-notify", "key": "slack-ops"}}]'
)


@pytest.mark.parametrize(("value", "rendered"), [("false", "false"), ("true", "true")])
def test_include_reporter_renders_as_its_env_var(value: str, rendered: str) -> None:
    result = _render_minimal(
        "broker.feedback.enabled=true",
        *_POSTGRES,
        f"broker.feedback.notify.includeReporter={value}",
    )

    assert result.returncode == 0, result.stderr
    assert re.search(
        rf'- name: FEEDBACK_NOTIFY_INCLUDE_REPORTER\n\s+value: "{rendered}"\n',
        result.stdout,
    ), result.stdout


def test_notification_channels_render_their_json_and_webhook_secrets() -> None:
    result = _render_minimal(
        "broker.feedback.enabled=true",
        *_POSTGRES,
        "broker.feedback.notify.channels[0]=slack-ops",
        set_jsons=(f"broker.notifications.channels={_NOTIFICATION_CHANNEL}",),
    )

    assert result.returncode == 0, result.stderr
    assert re.search(
        r'- name: NOTIFICATION_CHANNELS\n\s+value: "\[\{\\"name\\":\\"slack-ops\\",'
        r'\\"type\\":\\"slack\\"\}\]"\n',
        result.stdout,
    ), result.stdout
    assert re.search(
        r"- name: NOTIFICATION_WEBHOOK_URL_SLACK_OPS\n\s+valueFrom:\n"
        r'\s+secretKeyRef:\n\s+name: "af-notify"\n\s+key: "slack-ops"\n',
        result.stdout,
    )
    assert re.search(
        r'- name: FEEDBACK_NOTIFY_CHANNELS\n\s+value: "slack-ops"\n', result.stdout
    )
    assert re.search(
        r'- name: FEEDBACK_NOTIFY_EVENTS\n\s+value: "submitted"\n', result.stdout
    )


@pytest.mark.parametrize(
    "channel",
    [
        '[{"name": "slack-ops", "type": "email", '
        '"webhookSecret": {"name": "s", "key": "k"}}]',
        '[{"name": "Slack_Ops", "type": "slack", '
        '"webhookSecret": {"name": "s", "key": "k"}}]',
        '[{"name": "slack-ops", "type": "slack"}]',
        '[{"name": "mail", "type": "mailgun", "mailgun": {"domain": "mg.example.org", '
        '"from": "a@mg.example.org", "to": ["t@example.org"]}}]',
        '[{"name": "mail", "type": "mailgun", '
        '"apiKeySecret": {"name": "s", "key": "k"}}]',
        '[{"name": "mail", "type": "mailgun", "mailgun": {"domain": "mg.example.org", '
        '"from": "a@mg.example.org", "to": []}, '
        '"apiKeySecret": {"name": "s", "key": "k"}}]',
        '[{"name": "mail", "type": "mailgun", "mailgun": {"domain": "mg.example.org", '
        '"from": "a@mg.example.org", "to": ["t@example.org"], '
        '"apiBaseUrl": "http://api.mailgun.net"}, '
        '"apiKeySecret": {"name": "s", "key": "k"}}]',
        '[{"name": "mail", "type": "mailgun", "mailgun": {"domain": "mg.example.org", '
        '"from": "a@mg.example.org", "to": ["t@example.org"]}, '
        '"webhookSecret": {"name": "s", "key": "k"}}]',
        '[{"name": "slack-ops", "type": "slack", '
        '"webhookSecret": {"name": "s", "key": "k"}, '
        '"apiKeySecret": {"name": "s", "key": "k"}}]',
    ],
    ids=[
        "unknown-type",
        "bad-name",
        "no-webhook-secret",
        "mailgun-without-api-key-secret",
        "mailgun-without-settings",
        "mailgun-without-recipients",
        "mailgun-http-base-url",
        "mailgun-with-webhook-secret",
        "slack-with-api-key-secret",
    ],
)
def test_a_malformed_notification_channel_is_rejected(channel: str) -> None:
    result = _render_minimal(
        *_POSTGRES, set_jsons=(f"broker.notifications.channels={channel}",)
    )

    assert result.returncode != 0
    assert "notifications" in result.stderr


def _broker_env(rendered: str) -> dict[str, dict[str, object]]:
    """The broker container's env entries in *rendered*, keyed by name."""
    for doc in yaml.safe_load_all(rendered):
        if (
            doc
            and doc["kind"] == "Deployment"
            and doc["metadata"]["name"].endswith("broker")
        ):
            [container] = [
                c
                for c in doc["spec"]["template"]["spec"]["containers"]
                if c["name"] == "broker"
            ]
            return {var["name"]: var for var in container["env"]}
    raise AssertionError("no broker Deployment rendered")


@pytest.mark.parametrize(
    ("api_base_url", "expected"),
    [
        (None, "https://api.mailgun.net"),
        ("https://api.eu.mailgun.net", "https://api.eu.mailgun.net"),
    ],
    ids=["default-us", "eu"],
)
def test_a_mailgun_channel_renders_its_settings_and_api_key_secret(
    api_base_url: str | None, expected: str
) -> None:
    mailgun: dict[str, object] = {
        "domain": "mg.example.org",
        "from": "AF gateway <noreply@mg.example.org>",
        "to": ["triage@example.org"],
    }
    if api_base_url is not None:
        mailgun["apiBaseUrl"] = api_base_url
    channel = {
        "name": "triage-mail",
        "type": "mailgun",
        "mailgun": mailgun,
        "apiKeySecret": {"name": "mailgun", "key": "api-key"},
    }

    result = _render_minimal(
        *_POSTGRES,
        set_jsons=(f"broker.notifications.channels={json.dumps([channel])}",),
    )

    assert result.returncode == 0, result.stderr
    env = _broker_env(result.stdout)
    assert json.loads(str(env["NOTIFICATION_CHANNELS"]["value"])) == [
        {
            "name": "triage-mail",
            "type": "mailgun",
            "mailgun": {
                "domain": "mg.example.org",
                "api_base_url": expected,
                "from": "AF gateway <noreply@mg.example.org>",
                "to": ["triage@example.org"],
            },
        }
    ]
    assert env["NOTIFICATION_MAILGUN_API_KEY_TRIAGE_MAIL"]["valueFrom"] == {
        "secretKeyRef": {"name": "mailgun", "key": "api-key"}
    }
    assert "NOTIFICATION_WEBHOOK_URL_TRIAGE_MAIL" not in env


def test_credmon_without_its_settings_is_rejected() -> None:
    result = _render_minimal("broker.credmon.enabled=true")

    _assert_rejected_naming(
        result,
        ["htcondorApiUrl", "userDomain", "existingHtcondorApiTokenSecret"],
    )


@pytest.mark.parametrize(
    "signal",
    [
        "broker.tracing.enabled=true",
        "broker.metrics.otlp.enabled=true",
        "broker.usageEvents.otlp.enabled=true",
    ],
)
def test_otlp_signal_without_endpoint_is_rejected(signal: str) -> None:
    _assert_rejected_naming(_render_minimal(signal), ["otlp", "endpoint"])


def test_otlp_signal_with_endpoint_renders() -> None:
    result = _render_minimal(
        "broker.tracing.enabled=true",
        "broker.otlp.endpoint=http://collector.example.com:4318",
    )

    assert result.returncode == 0, result.stderr


def test_oauth21_provider_without_its_settings_is_rejected() -> None:
    result = _render_minimal(
        set_jsons=(f"broker.identityProviders={_OAUTH21_PROVIDER}",)
    )

    _assert_rejected_naming(result, ["publicOrigin", "existingStateKeySecret"])


def test_oauth21_provider_with_its_settings_renders() -> None:
    result = _render_minimal(
        *_PUBLIC_ORIGIN,
        *_STATE_KEY,
        set_jsons=(f"broker.identityProviders={_OAUTH21_PROVIDER}",),
    )

    assert result.returncode == 0, result.stderr


def test_the_removed_token_mint_client_is_unknown_to_the_schema() -> None:
    """The MCP OAuth bootstrap needs no Keycloak client; a leftover broker.tokenMint fails the install instead of configuring nothing."""
    result = _render_minimal("broker.tokenMint.clientId=example-client")

    _assert_rejected_naming(result, ["additional properties 'tokenMint' not allowed"])


def test_allowed_mcp_oauth_clients_render_as_a_json_list() -> None:
    allowed = ["https://client.example.org/oauth/client-metadata.json"]
    result = _render_minimal(
        set_jsons=(f"broker.mcpOAuth.allowedClientIds={json.dumps(allowed)}",)
    )

    assert result.returncode == 0, result.stderr
    env = _broker_env(result.stdout)
    assert json.loads(str(env["MCP_OAUTH_ALLOWED_CLIENT_IDS"]["value"])) == allowed


def test_no_allowed_mcp_oauth_clients_renders_no_env() -> None:
    result = _render_minimal()

    assert result.returncode == 0, result.stderr
    assert "MCP_OAUTH_ALLOWED_CLIENT_IDS" not in _broker_env(result.stdout)


def test_an_allowed_mcp_oauth_client_must_be_an_https_url() -> None:
    result = _render_minimal(
        set_jsons=('broker.mcpOAuth.allowedClientIds=["client.example.org"]',)
    )

    _assert_rejected_naming(result, ["allowedClientIds"])


@pytest.mark.parametrize(
    "provider",
    [
        _BROKER_ISSUED_PROVIDER,
        '[{"type": "condor-token", "alias": "condor-example", "serviceUrl": "https://condor.example.com"}]',
    ],
    ids=["broker-issued", "condor-token"],
)
def test_broker_signed_provider_without_signing_key_is_rejected(provider: str) -> None:
    result = _render_minimal(set_jsons=(f"broker.identityProviders={provider}",))

    _assert_rejected_naming(result, ["existingSigningKeySecret"])


def test_broker_signed_provider_with_signing_key_renders() -> None:
    result = _render_minimal(
        *_SIGNING_KEY,
        set_jsons=(f"broker.identityProviders={_BROKER_ISSUED_PROVIDER}",),
    )

    assert result.returncode == 0, result.stderr


def test_credmon_with_its_settings_renders() -> None:
    result = _render_minimal(
        "broker.credmon.enabled=true",
        "broker.credmon.htcondorApiUrl=http://condor.example.com:8080",
        "broker.credmon.userDomain=example.org",
        "broker.credmon.existingHtcondorApiTokenSecret=example-token",
        *_SIGNING_KEY,
        *_VAULT_CONNECTION,
        "broker.tokenRegistry.backend=vault",
        set_jsons=(f"broker.identityProviders={_KRB5_PROVIDER}",),
    )

    assert result.returncode == 0, result.stderr


def _token_issuer(result: subprocess.CompletedProcess[str]) -> str | None:
    """The BROKER_TOKEN_ISSUER env value in the render, or None when it is not set."""
    lines = result.stdout.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == "- name: BROKER_TOKEN_ISSUER":
            return lines[index + 1].split("value:", 1)[1].strip().strip('"')
    return None


def test_unset_token_issuer_defaults_to_the_mcp_origin() -> None:
    result = _render_minimal(
        *_SIGNING_KEY, "broker.publicOrigin=https://portal.example.com"
    )

    assert result.returncode == 0, result.stderr
    assert _token_issuer(result) == "https://mcp.example.com"


def test_explicit_token_issuer_wins_over_the_mcp_origin() -> None:
    result = _render_minimal(
        *_SIGNING_KEY, "broker.identityToken.issuer=https://issuer.example.org"
    )

    assert result.returncode == 0, result.stderr
    assert _token_issuer(result) == "https://issuer.example.org"


def test_unset_token_issuer_without_ingress_defaults_to_the_mcp_origin() -> None:
    result = _render_minimal(*_SIGNING_KEY, "ingress.enabled=false")

    assert result.returncode == 0, result.stderr
    assert _token_issuer(result) == "https://mcp.example.com"


def test_explicit_token_issuer_wins_without_ingress() -> None:
    result = _render_minimal(
        *_SIGNING_KEY,
        "ingress.enabled=false",
        "broker.identityToken.issuer=https://issuer.example.org",
    )

    assert result.returncode == 0, result.stderr
    assert _token_issuer(result) == "https://issuer.example.org"


def _env_value(result: subprocess.CompletedProcess[str], name: str) -> str | None:
    """The first env value named *name* in the render, or None when it is not set."""
    lines = result.stdout.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == f"- name: {name}":
            return lines[index + 1].split("value:", 1)[1].strip().strip('"')
    return None


def test_gateway_deployment_takes_every_public_url_from_the_hosts() -> None:
    result = _render_minimal(
        *_SIGNING_KEY,
        *_STATE_KEY,
        *_VAULT_CONNECTION,
        *_PUBLIC_ORIGIN,
        "ingress.enabled=false",
        "hosts.mcp=gateway-mcp.example.org",
        "hosts.portal=gateway-portal.example.org",
        set_jsons=(f"broker.identityProviders={_OAUTH21_PROVIDER}",),
    )

    assert result.returncode == 0, result.stderr
    assert "kind: Ingress" not in result.stdout
    assert _token_issuer(result) == "https://gateway-mcp.example.org"
    assert _env_value(result, "PORTAL_URL") == "https://gateway-portal.example.org"
    assert (
        _env_value(result, "OAUTH21_CLIENT_ID")
        == "https://gateway-mcp.example.org/.well-known/cimd"
    )


def test_ingress_hosts_come_from_the_hosts() -> None:
    result = _render_minimal(
        "hosts.mcp=gateway-mcp.example.org",
        "hosts.portal=gateway-portal.example.org",
    )

    assert result.returncode == 0, result.stderr
    assert 'host: "gateway-mcp.example.org"' in result.stdout
    assert 'host: "gateway-portal.example.org"' in result.stdout


@pytest.mark.parametrize(
    ("sets", "enabled"),
    [
        ((), "false"),
        (
            (
                "broker.feedback.enabled=true",
                *_POSTGRES,
            ),
            "true",
        ),
    ],
    ids=["off", "on"],
)
def test_the_portal_config_says_whether_the_feedback_inbox_is_on(
    sets: tuple[str, ...], enabled: str
) -> None:
    """The portal shows its inbox pages from /config.json, rendered from the same value the broker reads."""
    result = _render_minimal(*sets)

    assert result.returncode == 0, result.stderr
    assert re.search(
        rf'"features": \{{\n\s+"feedback": {enabled}\n\s+\}}', result.stdout
    ), result.stdout


def test_permission_map_reserved_keys_pass_the_schema_into_services_yaml() -> None:
    """A required_permission map's __default__, __resource__ and __prompt__ keys are accepted and rendered verbatim (#600)."""
    result = _helm_template(
        set_jsons=(
            'aggregator.services=[{"name": "toy", "prefix": "toy", '
            '"url": "http://rucio-mcp.example.svc.cluster.local/site/example", '
            '"required_permission": {"__default__": "read_data", '
            '"__resource__": "read_files", "__prompt__": "__none__", '
            '"list_things": "read_data"}}]',
        )
    )

    assert result.returncode == 0, result.stderr
    for line in (
        "__default__: read_data",
        "__resource__: read_files",
        "__prompt__: __none__",
    ):
        assert line in result.stdout


_EXCLUDING_SERVICE = (
    '"name": "toy", "prefix": "toy", '
    '"url": "http://rucio-mcp.example.svc.cluster.local/site/example", '
    '"required_permission": "__none__", '
)


def test_exclude_tools_map_of_reasons_passes_the_schema_into_services_yaml() -> None:
    """exclude_tools maps each native tool name to the reason callers are shown (#575)."""
    result = _helm_template(
        set_jsons=(
            f'aggregator.services=[{{{_EXCLUDING_SERVICE}"exclude_tools": '
            '{"list_all": "Unpaginated; use get_one."}}]',
        )
    )

    assert result.returncode == 0, result.stderr
    assert "list_all: Unpaginated; use get_one." in result.stdout


@pytest.mark.parametrize(
    "exclude_tools",
    [
        pytest.param('["list_all"]', id="list_form"),
        pytest.param('{"list_all": ""}', id="empty_reason"),
        pytest.param('{"list_all": 3}', id="non_string_reason"),
    ],
)
def test_exclude_tools_without_a_reason_per_name_is_rejected(
    exclude_tools: str,
) -> None:
    result = _helm_template(
        set_jsons=(
            f'aggregator.services=[{{{_EXCLUDING_SERVICE}"exclude_tools": '
            f"{exclude_tools}}}]",
        )
    )

    assert result.returncode != 0
    assert "values don't meet the specifications of the schema" in result.stderr
    assert "exclude_tools" in result.stderr
