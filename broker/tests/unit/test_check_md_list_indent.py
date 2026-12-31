"""``scripts/check-md-list-indent.py`` keeps nested list content at 4 spaces.

The docs site renders with Python-Markdown, which only nests a block inside a
list item when the block is indented by 4 spaces per level. A code fence, a
second paragraph, a table or a nested list indented by 2 or 3 spaces (valid
CommonMark, so it looks right on GitHub) falls out of the list on the site and
restarts its numbering.
"""

from __future__ import annotations

import importlib.util
from typing import TYPE_CHECKING

import pytest
from check_chart_version_support import _REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path
    from types import ModuleType

_SCRIPT = _REPO_ROOT / "scripts" / "check-md-list-indent.py"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_md_list_indent", _SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("1. Run:\n\n   ```bash\n   ls\n   ```\n", id="fence-3"),
        pytest.param("1. First.\n\n   Second paragraph.\n", id="paragraph-3"),
        pytest.param("- First.\n\n  Second paragraph.\n", id="paragraph-2"),
        pytest.param("1. Table:\n\n   | a | b |\n   | - | - |\n", id="table-3"),
        pytest.param("- outer\n  - inner\n", id="nested-list-2"),
        pytest.param("1. outer\n   - inner\n", id="nested-list-3"),
        pytest.param("1. Run:\n   ```bash\n   ls\n   ```\n", id="fence-no-blank"),
        pytest.param(
            "- outer\n\n    - inner\n\n      Inner paragraph.\n", id="second-level-6"
        ),
    ],
)
def test_nested_block_indented_less_than_four_is_flagged(text: str) -> None:
    script = _load_script()

    assert script.find_violations(text)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("1. Run:\n\n    ```bash\n    ls\n    ```\n", id="fence-4"),
        pytest.param("1. First.\n\n    Second paragraph.\n", id="paragraph-4"),
        pytest.param("- outer\n    - inner\n", id="nested-list-4"),
        pytest.param(
            "1. A long item that\n   wraps onto a second line.\n", id="wrapped-line-3"
        ),
        pytest.param(
            "- A long item that\n  wraps onto a second line.\n", id="wrapped-line-2"
        ),
        pytest.param(
            "- outer\n\n    - inner\n\n        Inner paragraph.\n", id="second-level-8"
        ),
        pytest.param(
            "1. Item.\n\nA paragraph after the list.\n\n```yaml\nkey:\n  nested: 1\n```\n",
            id="code-after-list",
        ),
        pytest.param(
            "1. Run:\n\n    ```yaml\n    a:\n      b: 1\n       c: 2\n    ```\n",
            id="fence-body-indent-ignored",
        ),
        pytest.param("Text.\n\n```python\n  x = 1\n```\n", id="top-level-fence"),
    ],
)
def test_four_space_nesting_and_plain_lines_pass(text: str) -> None:
    script = _load_script()

    assert script.find_violations(text) == []


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("1. A.\n\n    More of A.\n2. B.\n", id="after-paragraph"),
        pytest.param(
            "1. Run:\n\n    ```bash\n    ls\n    ```\n2. B.\n", id="after-fence"
        ),
        pytest.param(
            "- a\n\n    - inner\n\n        More of inner.\n    - next inner\n",
            id="nested-level",
        ),
    ],
)
def test_sibling_item_without_blank_line_after_multi_block_item_is_flagged(
    text: str,
) -> None:
    """Python-Markdown reads such a marker as a wrapped line of the block above."""
    script = _load_script()

    assert script.find_violations(text)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("1. A.\n2. B.\n", id="tight-list"),
        pytest.param("1. A.\n\n    More of A.\n\n2. B.\n", id="blank-before-sibling"),
        pytest.param("- a\n    - b\n    - c\n- d\n", id="tight-nested-list"),
        pytest.param("1. A.\n\n2. B.\n3. C.\n", id="loose-then-tight"),
    ],
)
def test_sibling_item_after_single_block_item_passes(text: str) -> None:
    script = _load_script()

    assert script.find_violations(text) == []


def test_violation_reports_line_number() -> None:
    script = _load_script()

    violations = script.find_violations(
        "Intro.\n\n1. Run:\n\n   ```bash\n   ls\n   ```\n"
    )

    assert [lineno for lineno, _ in violations] == [5]


def test_main_fails_and_names_file_and_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = _load_script()
    doc = tmp_path / "doc.md"
    doc.write_text("1. First.\n\n   Second paragraph.\n")

    assert script.main([str(doc)]) == 1
    assert f"{doc}:3:" in capsys.readouterr().err


def test_main_passes_clean_file(tmp_path: Path) -> None:
    script = _load_script()
    doc = tmp_path / "doc.md"
    doc.write_text("1. First.\n\n    Second paragraph.\n")

    assert script.main([str(doc)]) == 0
