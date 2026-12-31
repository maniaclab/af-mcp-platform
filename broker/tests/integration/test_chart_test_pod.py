"""The chart's ``helm test`` pod, rendered live with ``helm``: it carries no Kubernetes credential."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CHART = _REPO_ROOT / "charts" / "af-mcp-platform"
_BASE_VALUES = _CHART / "ci" / "test-values.yaml"


def _test_pod() -> dict[str, Any]:
    result = subprocess.run(
        [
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
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    [pod] = [
        doc
        for doc in yaml.safe_load_all(result.stdout)
        if doc
        and doc["kind"] == "Pod"
        and doc["metadata"]["name"] == "af-mcp-platform-test-connection"
    ]
    return pod["spec"]


def test_the_test_pod_has_no_service_account_token() -> None:
    """The test pod only fetches the broker's /v1/healthz: it never calls the Kubernetes API or Vault."""
    assert _test_pod()["automountServiceAccountToken"] is False
