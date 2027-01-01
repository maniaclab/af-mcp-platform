"""The daily status report's CronJob (issue #662), rendered live with ``helm``: present only when enabled, run with the broker's image and configuration files and the settings the report reads, given the broker's egress, and refused when its channels are wrong."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CHART = _REPO_ROOT / "charts" / "af-mcp-platform"
_BASE_VALUES = _CHART / "ci" / "test-values.yaml"
_CHANNELS = [
    {
        "name": "admins-mail",
        "type": "mailgun",
        "mailgun": {
            "domain": "mg.example.org",
            "from": "AF <noreply@mg.example.org>",
            "to": ["admins@example.org"],
        },
        "apiKeySecret": {"name": "mailgun", "key": "api-key"},
    }
]
_POSTGRES = (
    "broker.postgres.existingSecret.name=example-dsn",
    "broker.postgres.networkPolicy.podSelector.app=postgres",
)
_ENABLED = (
    *_POSTGRES,
    "broker.reports.daily.enabled=true",
    "broker.reports.daily.channels[0]=admins-mail",
)


def _helm_template(
    *sets: str, set_jsons: tuple[str, ...] = ()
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
        str(_BASE_VALUES),
    ]
    for assignment in sets:
        command += ["--set", assignment]
    for assignment in set_jsons:
        command += ["--set-json", assignment]
    return subprocess.run(command, check=False, capture_output=True, text=True)


def _render(*sets: str) -> dict[tuple[str, str], dict[str, Any]]:
    result = _helm_template(
        *sets, set_jsons=(f"broker.notifications.channels={json.dumps(_CHANNELS)}",)
    )
    assert result.returncode == 0, result.stderr
    return {
        (doc["kind"], doc["metadata"]["name"]): doc
        for doc in yaml.safe_load_all(result.stdout)
        if doc
    }


_CRONJOB = ("CronJob", "af-mcp-platform-broker-daily-report")
_JOB_POLICY = ("NetworkPolicy", "af-mcp-platform-broker-job")


def test_no_cronjob_or_job_policy_by_default() -> None:
    # The base values turn the token and offboarding sweeps on, which have
    # their own job pods.
    docs = _render(
        *_POSTGRES, "tokenSweep.enabled=false", "broker.offboarding.enabled=false"
    )
    assert _CRONJOB not in docs
    assert _JOB_POLICY not in docs


def test_the_cronjob_runs_the_report_command_once_at_a_time() -> None:
    cronjob = _render(*_ENABLED)[_CRONJOB]

    spec = cronjob["spec"]
    assert spec["schedule"] == "0 15 * * *"
    assert spec["timeZone"] == "Etc/UTC"
    assert spec["concurrencyPolicy"] == "Forbid"
    assert spec["successfulJobsHistoryLimit"] == 3
    assert spec["failedJobsHistoryLimit"] == 3
    assert spec["jobTemplate"]["spec"]["backoffLimit"] == 2
    pod = spec["jobTemplate"]["spec"]["template"]["spec"]
    [container] = pod["containers"]
    assert "command" not in container
    assert container["args"] == ["af-mcp-broker", "report", "daily"]
    assert pod["restartPolicy"] == "Never"


def test_the_cronjob_renders_without_the_feedback_inbox() -> None:
    """The report needs the notification outbox, not the feedback inbox (#666)."""
    docs = _render(*_ENABLED, "broker.feedback.enabled=false")

    job_pod = docs[_CRONJOB]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    [job] = job_pod["containers"]
    env = {var["name"]: var.get("value") for var in job["env"]}
    assert env["FEEDBACK_ENABLED"] == "false"
    assert env["REPORT_DAILY_CHANNELS"] == "admins-mail"


def test_the_schedule_is_configurable() -> None:
    cronjob = _render(*_ENABLED, "broker.reports.daily.schedule=30 6 * * *")[_CRONJOB]
    assert cronjob["spec"]["schedule"] == "30 6 * * *"


def _env(container: dict[str, Any]) -> dict[str, Any]:
    return {
        var["name"]: var.get("value", var.get("valueFrom")) for var in container["env"]
    }


def test_the_job_pod_has_the_broker_s_image_settings_and_files() -> None:
    docs = _render(*_ENABLED, "broker.reports.daily.includeUsers=true")
    deployment = docs[("Deployment", "af-mcp-platform-broker")]
    broker_pod = deployment["spec"]["template"]["spec"]
    [broker] = broker_pod["containers"]
    job_pod = docs[_CRONJOB]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    [job] = job_pod["containers"]

    assert job["image"] == broker["image"]
    assert job["securityContext"] == broker["securityContext"]
    assert job_pod["securityContext"] == broker_pod["securityContext"]
    assert job_pod["serviceAccountName"] == broker_pod["serviceAccountName"]
    job_env, broker_env = _env(job), _env(broker)
    # The job's settings are the broker's own, but only those the report
    # reads (issue #753; test_chart_broker_jobs.py pins the set).
    assert {
        name: value for name, value in broker_env.items() if name in job_env
    } == job_env
    assert job_env["REPORT_DAILY_CHANNELS"] == "admins-mail"
    assert job_env["REPORT_DAILY_INCLUDE_USERS"] == "true"
    assert job_env["REPORT_GATEWAY_HOST"] == "mcp.example.com"
    assert job_env["POSTGRES_DSN"] == {
        "secretKeyRef": {"name": "example-dsn", "key": "uri"}
    }
    assert job_env["POSTGRES_POOL_MAX_SIZE"] == "10"
    # The replicas deliver what the report enqueues: no channel credential.
    assert "NOTIFICATION_MAILGUN_API_KEY_ADMINS_MAIL" in broker_env
    assert "NOTIFICATION_MAILGUN_API_KEY_ADMINS_MAIL" not in job_env
    # includeUsers: the report names users from the directory.
    assert "KEYCLOAK_ADMIN_CLIENT_SECRET" in job_env
    assert job["volumeMounts"] == broker["volumeMounts"][:2]
    assert job_pod["volumes"] == broker_pod["volumes"][:2]


def test_credmon_settings_reach_the_job() -> None:
    docs = _render(
        *_ENABLED,
        "broker.credmon.enabled=true",
        "broker.credmon.htcondorApiUrl=http://htcondor-api.example.svc:8080",
        "broker.credmon.userDomain=example.org",
        "broker.credmon.existingHtcondorApiTokenSecret=credmon-token",
        "networkPolicy.egress.endpoints.htcondor-api\\.example\\.svc.podSelector.app=htcondor-api",
    )
    pod = docs[_CRONJOB]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    [job] = pod["containers"]
    assert _env(job)["CREDMON_ENABLED"] == "true"
    assert (
        _env(job)["CREDMON_HTCONDOR_API_URL"] == "http://htcondor-api.example.svc:8080"
    )


def test_job_pods_get_the_broker_s_egress_and_not_its_service() -> None:
    docs = _render(*_ENABLED)
    broker_policy = docs[("NetworkPolicy", "af-mcp-platform-broker")]
    job_policy = docs[_JOB_POLICY]
    template = docs[_CRONJOB]["spec"]["jobTemplate"]["spec"]["template"]
    service = docs[("Service", "af-mcp-platform-broker")]

    assert job_policy["spec"]["egress"] == broker_policy["spec"]["egress"]
    assert job_policy["spec"]["policyTypes"] == ["Ingress", "Egress"]
    assert "ingress" not in job_policy["spec"]
    labels = template["metadata"]["labels"]
    assert job_policy["spec"]["podSelector"]["matchLabels"].items() <= labels.items()
    assert not broker_policy["spec"]["podSelector"]["matchLabels"].items() <= (
        labels.items()
    )
    assert not service["spec"]["selector"].items() <= labels.items()


def test_job_egress_reaches_the_platform_database() -> None:
    docs = _render(*_ENABLED, "broker.postgres.networkPolicy.namespace=db")
    egress = docs[_JOB_POLICY]["spec"]["egress"]
    postgres = [
        rule
        for rule in egress
        if any(
            peer.get("podSelector", {}).get("matchLabels") == {"app": "postgres"}
            for peer in rule.get("to", [])
        )
    ]
    assert [rule["ports"] for rule in postgres] == [[{"protocol": "TCP", "port": 5432}]]


# ci/test-values.yaml declares a store in a Secret; this clears it.
_NO_SHARED_STATE = "broker.sharedState.existingSecret.name="


def test_the_job_reads_the_shared_state_store_from_a_secret() -> None:
    """Issue #719: the report reads each service's status where the replicas record it."""
    docs = _render(*_ENABLED)
    pod = docs[_CRONJOB]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    [job] = pod["containers"]
    env = _env(job)
    assert env["SHARED_STATE_URL"] == {
        "secretKeyRef": {"name": "example-redis-url", "key": "url"}
    }
    assert env["SHARED_STATE_KEY_PREFIX"] == "af-mcp-platform:"

    store = [
        rule
        for rule in docs[_JOB_POLICY]["spec"]["egress"]
        if any(
            peer.get("podSelector", {}).get("matchLabels")
            == {"app.kubernetes.io/name": "redis"}
            for peer in rule.get("to", [])
        )
    ]
    assert [rule["ports"] for rule in store] == [[{"protocol": "TCP", "port": 6379}]]
    [peer] = store[0]["to"]
    assert peer["namespaceSelector"]["matchLabels"] == {
        "kubernetes.io/metadata.name": "cache"
    }


def test_the_job_reads_the_shared_state_store_from_a_url() -> None:
    docs = _render(
        *_ENABLED,
        _NO_SHARED_STATE,
        "broker.sharedState.url=redis://redis.example.svc:6379/0",
        "broker.sharedState.keyPrefix=af:",
        "broker.sharedState.networkPolicy.cidr=10.20.0.0/24",
    )
    pod = docs[_CRONJOB]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    [job] = pod["containers"]
    env = _env(job)
    assert env["SHARED_STATE_URL"] == "redis://redis.example.svc:6379/0"
    assert env["SHARED_STATE_KEY_PREFIX"] == "af:"
    egress = docs[_JOB_POLICY]["spec"]["egress"]
    assert {
        "to": [{"ipBlock": {"cidr": "10.20.0.0/24"}}],
        "ports": [{"protocol": "TCP", "port": 6379}],
    } in egress


def test_without_a_shared_state_store_the_job_has_no_store_settings() -> None:
    docs = _render(*_ENABLED, _NO_SHARED_STATE, "broker.replicaCount=1")
    pod = docs[_CRONJOB]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    [job] = pod["containers"]
    assert "SHARED_STATE_URL" not in _env(job)
    assert "SHARED_STATE_KEY_PREFIX" not in _env(job)


@pytest.mark.parametrize(
    ("sets", "fragment"),
    [
        (
            ("broker.reports.daily.channels[0]=nowhere",),
            'broker.reports.daily.channels names "nowhere"',
        ),
    ],
)
def test_wrong_report_settings_fail_the_render(
    sets: tuple[str, ...], fragment: str
) -> None:
    result = _helm_template(
        *_ENABLED,
        *sets,
        set_jsons=(f"broker.notifications.channels={json.dumps(_CHANNELS)}",),
    )
    assert result.returncode != 0
    assert fragment in result.stderr


def test_enabled_without_channels_is_rejected_by_the_schema() -> None:
    result = _helm_template(
        *_POSTGRES,
        "broker.reports.daily.enabled=true",
    )
    assert result.returncode != 0
    assert "channels" in result.stderr


def test_enabled_without_the_platform_dsn_is_rejected_by_the_schema() -> None:
    result = _helm_template(
        "broker.reports.daily.enabled=true",
        "broker.reports.daily.channels[0]=admins-mail",
        set_jsons=(f"broker.notifications.channels={json.dumps(_CHANNELS)}",),
    )
    assert result.returncode != 0
    assert "postgres" in result.stderr
    assert "existingSecret" in result.stderr


def test_an_unknown_report_key_is_rejected_by_the_schema() -> None:
    result = _helm_template("broker.reports.daily.includeUser=true")
    assert result.returncode != 0
    assert "includeUser" in result.stderr
