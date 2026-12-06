"""The broker's CronJobs (issue #663), rendered live with ``helm``: each runs one ``af-mcp-broker`` command through the shared job helper, only when its feature needs it, its pods never match the broker Service, and the job NetworkPolicy renders whenever any of them does."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CHART = _REPO_ROOT / "charts" / "af-mcp-platform"
_CI_VALUES = sorted((_CHART / "ci").glob("*-values.yaml"))
_BASE_VALUES = _CHART / "ci" / "test-values.yaml"
_CREDMON_VALUES = _CHART / "ci" / "credmon-values.yaml"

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


def _helm_template(values: Path, *sets: str) -> subprocess.CompletedProcess[str]:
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
    for assignment in sets:
        command += ["--set", assignment]
    return subprocess.run(command, check=False, capture_output=True, text=True)


def _render(*sets: str, values: Path = _BASE_VALUES) -> dict[tuple[str, str], Any]:
    result = _helm_template(values, *sets)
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
        docs = _render("tokenSweep.enabled=true", values=values)
        names |= {name for (kind, name) in docs if kind == "CronJob"}

    assert {
        "af-mcp-platform-broker-daily-report",
        "af-mcp-platform-broker-usage-rollup",
        "af-mcp-platform-broker-credmon-sync",
        "af-mcp-platform-broker-token-sweep",
    } <= names


@pytest.mark.parametrize(
    ("sets", "values", "cronjob"),
    [
        ((*_NO_SWEEP, *_ROLLUP), _BASE_VALUES, _ROLLUP_JOB),
        (_NO_SWEEP, _CREDMON_VALUES, _CREDMON_JOB),
        ((), _BASE_VALUES, _SWEEP_JOB),
    ],
    ids=["usage-rollup", "credmon-sync", "token-sweep"],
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
    docs = _render(*_NO_SWEEP)
    assert not [name for (kind, name) in docs if kind == "CronJob"]
    assert _JOB_POLICY not in docs


@pytest.mark.parametrize(
    ("sets", "values", "cronjob"),
    [
        (_ROLLUP, _BASE_VALUES, _ROLLUP_JOB),
        ((), _CREDMON_VALUES, _CREDMON_JOB),
        ((), _BASE_VALUES, _SWEEP_JOB),
    ],
    ids=["usage-rollup", "credmon-sync", "token-sweep"],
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
