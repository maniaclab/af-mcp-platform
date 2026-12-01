"""``CLAUDE.md`` lists every module the import-linter layer contract places.

Agents read the layer paragraph in ``CLAUDE.md`` ("Broker structure") to learn
where a module sits; ``broker/pyproject.toml`` is what ``lint-imports``
enforces. A module named in one and missing from the other misleads the agent.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PYPROJECT = _REPO_ROOT / "broker" / "pyproject.toml"
_CLAUDE_MD = _REPO_ROOT / "CLAUDE.md"


def _layer_modules() -> set[str]:
    contracts = tomllib.loads(_PYPROJECT.read_text())["tool"]["importlinter"][
        "contracts"
    ]
    (layers,) = [c["layers"] for c in contracts if c["type"] == "layers"]
    return {name.strip() for layer in layers for name in layer.split("|")}


def _layer_paragraph() -> str:
    (paragraph,) = [
        p
        for p in _CLAUDE_MD.read_text().split("\n\n")
        if p.startswith("Modules sit in fixed import layers")
    ]
    return paragraph


def test_claude_md_names_every_layered_module() -> None:
    named = set(re.findall(r"`([A-Za-z_][A-Za-z0-9_]*)`", _layer_paragraph()))

    assert sorted(_layer_modules() - named) == []
