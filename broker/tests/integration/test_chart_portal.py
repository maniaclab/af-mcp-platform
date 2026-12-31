"""The portal's pod, rendered live with ``helm``: it carries no Kubernetes credential, and its nginx sends the HSTS header the chart configures."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CHART = _REPO_ROOT / "charts" / "af-mcp-platform"
_BASE_VALUES = _CHART / "ci" / "test-values.yaml"
_NGINX_TEMPLATE = _REPO_ROOT / "portal" / "nginx.conf.template"


def _portal_pod(*sets: str) -> dict[str, Any]:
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
            *[arg for assignment in sets for arg in ("--set", assignment)],
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    [deployment] = [
        doc
        for doc in yaml.safe_load_all(result.stdout)
        if doc
        and doc["kind"] == "Deployment"
        and doc["metadata"]["name"] == "af-mcp-platform-portal"
    ]
    return deployment["spec"]["template"]["spec"]


def _env(pod: dict[str, Any]) -> dict[str, str]:
    [container] = pod["containers"]
    return {var["name"]: var["value"] for var in container["env"]}


def test_the_portal_has_no_service_account_token() -> None:
    """The portal is static files behind nginx: it never calls the Kubernetes API or Vault."""
    pod = _portal_pod()

    assert pod["automountServiceAccountToken"] is False
    assert "serviceAccountName" not in pod


def test_hsts_is_on_by_default() -> None:
    env = _env(_portal_pod())

    assert env["STRICT_TRANSPORT_SECURITY"] == "max-age=86400"
    assert "STRICT_TRANSPORT_SECURITY" in env["NGINX_ENVSUBST_FILTER"]


@pytest.mark.parametrize(
    ("sets", "header"),
    [
        (
            (
                "portal.hsts.maxAge=31536000",
                "portal.hsts.includeSubDomains=true",
            ),
            "max-age=31536000; includeSubDomains",
        ),
        (("portal.hsts.enabled=false",), ""),
    ],
    ids=["one-year-with-subdomains", "disabled"],
)
def test_hsts_is_configurable(sets: tuple[str, ...], header: str) -> None:
    """An empty value makes nginx's add_header send no header at all."""
    assert _env(_portal_pod(*sets))["STRICT_TRANSPORT_SECURITY"] == header


def test_every_nginx_header_block_sends_hsts() -> None:
    """nginx drops the server's add_header lines in a location that has its own, so each one repeats the header."""
    template = _NGINX_TEMPLATE.read_text()
    blocks_with_headers = template.count(
        'add_header X-Content-Type-Options "nosniff" always;'
    )

    assert (
        template.count(
            'add_header Strict-Transport-Security "${STRICT_TRANSPORT_SECURITY}" always;'
        )
        == blocks_with_headers
    )
