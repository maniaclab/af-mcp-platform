"""Every manifest the chart renders, for each CI values file, is free of trailing whitespace.

A template action that is not chomped (``{{-`` / ``-}}``) leaves its
indentation behind on an otherwise blank line; the manifests still parse, but
the whitespace shows up in every diff of the rendered output (Flux, ``helm
diff``).
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

import pytest
from config_chart_env_support import _CHART, _VALUES_FILES

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("values", _VALUES_FILES, ids=lambda p: p.name)
def test_no_rendered_line_ends_in_whitespace(values: Path) -> None:
    rendered = subprocess.run(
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
            str(values),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    trailing = [
        f"{number}: {line!r}"
        for number, line in enumerate(rendered.splitlines(), start=1)
        if line != line.rstrip()
    ]
    assert trailing == [], "\n".join(trailing)
