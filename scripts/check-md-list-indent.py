#!/usr/bin/env python3
"""Fail when a block nested in a Markdown list item is indented by less than 4.

The docs site is rendered by Python-Markdown, which nests a block inside a list
item only when it is indented by 4 spaces per level. CommonMark (and so GitHub)
also accepts the marker width (3 for ``1.``, 2 for ``-``), so a code fence,
second paragraph, table or nested list indented that way looks right on GitHub
but falls out of the list on the site, restarting its numbering. Wrapped lines
of an item's own paragraph are not nested blocks and may use any indent.

Once an item holds more than one block, Python-Markdown also needs a blank line
before the next item: without one it reads the next marker as a wrapped line of
the block above, and that item and the ones after it disappear into it.

Usage:
    python3 scripts/check-md-list-indent.py README.md docs/*.md
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_LIST_MARKER = re.compile(r"[-*+]\s|\d+[.)]\s")
_FENCE = re.compile(r"(`{3,}|~{3,})")
_NESTING = 4
_UNDER_INDENTED = (
    f"nested list content must be indented by a multiple of {_NESTING} spaces"
)
_NO_BLANK_BEFORE_ITEM = (
    "a list item after a multi-block item needs a blank line before it"
)


def find_violations(text: str) -> list[tuple[int, str]]:
    """Return ``(line number, reason)`` for each line the site would misrender."""
    violations: list[tuple[int, str]] = []
    in_list = False
    prev_blank = True
    # (marker indent, whether the item has had a blank line) per open list item.
    open_items: list[tuple[int, bool]] = []
    fence: str | None = None
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if fence is not None:
            # Lines inside a fenced block are code; only the closing fence ends it.
            if stripped.startswith(fence) and not stripped.strip(fence[0]).strip():
                fence = None
            prev_blank = False
            continue
        if not stripped.strip():
            prev_blank = True
            open_items = [(item_indent, True) for item_indent, _ in open_items]
            continue
        is_marker = _LIST_MARKER.match(stripped) is not None
        fence_match = _FENCE.match(stripped)
        if is_marker:
            closed = [seen for item_indent, seen in open_items if item_indent >= indent]
            if not prev_blank and any(closed):
                violations.append((lineno, _NO_BLANK_BEFORE_ITEM))
            open_items = [item for item in open_items if item[0] < indent]
            open_items.append((indent, False))
        if indent == 0:
            if is_marker:
                in_list = True
            elif prev_blank or stripped.startswith("#"):
                in_list = False
                open_items = []
        elif in_list and indent % _NESTING:
            starts_block = (
                prev_blank
                or is_marker
                or fence_match is not None
                or stripped.startswith(("|", ">"))
            )
            if starts_block:
                violations.append((lineno, _UNDER_INDENTED))
        if fence_match is not None:
            fence = fence_match.group(1)
        prev_blank = False
    return violations


def main(argv: list[str]) -> int:
    """Return 1 and list each violation when any file in ``argv`` has one."""
    status = 0
    for name in argv:
        for lineno, reason in find_violations(Path(name).read_text()):
            print(f"{name}:{lineno}: {reason}", file=sys.stderr)  # noqa: T201
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
