"""Per-channel-type formatting of a notification (issue #587): trusted structure, untrusted values escaped so they cannot mention, link or restyle."""

from __future__ import annotations

import json
from typing import Any

import pytest

from af_mcp_broker.notifications import Notice, render, render_blocks

_NOTICE = Notice(
    title="New feedback report",
    fields=(("Category", "broken_tool"), ("Service", "servicex_service")),
    quote="servicex_get_structure returns a 500",
    link="https://portal.example.org/triage?report=abc",
    link_text="Open in the portal",
)


def test_slack_text() -> None:
    assert render("slack", _NOTICE) == (
        "*New feedback report*\n"
        "*Category:* broken_tool\n"
        "*Service:* servicex_service\n"
        "> servicex_get_structure returns a 500\n"
        "<https://portal.example.org/triage?report=abc|Open in the portal>"
    )


def test_mattermost_text() -> None:
    assert render("mattermost", _NOTICE) == (
        "**New feedback report**\n"
        "**Category:** broken\\_tool\n"
        "**Service:** servicex\\_service\n"
        "> servicex\\_get\\_structure returns a 500\n"
        "[Open in the portal](https://portal.example.org/triage?report=abc)"
    )


def test_a_notice_without_a_link_or_quote_leaves_those_lines_out() -> None:
    notice = Notice(title="T", fields=(("Report", "abc"),), quote=None, link=None)

    assert render("slack", notice) == "*T*\n*Report:* abc"
    assert render("mattermost", notice) == "**T**\n**Report:** abc"


@pytest.mark.parametrize(
    "hostile",
    ["<!channel> look", "<https://evil.example|click>", "a & b > c"],
)
def test_slack_escapes_control_characters_in_untrusted_text(hostile: str) -> None:
    text = render("slack", Notice(title="T", fields=(), quote=hostile, link=None))

    quoted = text.split("\n")[1]
    assert "<" not in quoted
    assert ">" not in quoted.removeprefix("> ")
    assert quoted == "> " + hostile.replace("&", "&amp;").replace("<", "&lt;").replace(
        ">", "&gt;"
    )


@pytest.mark.parametrize("mention", ["@channel", "@all", "@here", "@someone"])
def test_mattermost_breaks_mentions_in_untrusted_text(mention: str) -> None:
    text = render(
        "mattermost", Notice(title="T", fields=(), quote=f"hi {mention}", link=None)
    )

    assert mention not in text
    assert f"@\u200b{mention[1:]}" in text


def test_mattermost_escapes_markdown_links_in_untrusted_text() -> None:
    text = render(
        "mattermost",
        Notice(title="T", fields=(), quote="[x](https://evil.example)", link=None),
    )

    assert "](" not in text
    assert "\\[x\\]\\(https://evil\\.example\\)" in text


def test_newlines_in_untrusted_text_cannot_start_new_lines() -> None:
    """A value is one line, so it cannot forge another field or quote."""
    notice = Notice(
        title="T", fields=(("Service", "a\n*Category:* forged"),), quote=None, link=None
    )

    for channel_type in ("slack", "mattermost"):
        assert render(channel_type, notice).count("\n") == 1


# ---------------------------------------------------------------------------
# Slack Block Kit: trusted layout, untrusted values in escaped plain_text
# ---------------------------------------------------------------------------


def _text_objects(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every text object in *blocks*, wherever it sits."""
    found: list[dict[str, Any]] = []

    def _walk(node: object) -> None:
        if isinstance(node, dict):
            if node.get("type") in ("plain_text", "mrkdwn"):
                found.append(node)
                return
            for child in node.values():
                _walk(child)
        elif isinstance(node, list):
            for child in node:
                _walk(child)

    _walk(blocks)
    return found


def _slack_blocks(notice: Notice) -> list[dict[str, Any]]:
    blocks = render_blocks("slack", notice)
    assert blocks is not None
    return blocks


def test_slack_blocks_layout() -> None:
    assert render_blocks("slack", _NOTICE) == [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "New feedback report"},
        },
        {
            "type": "section",
            "fields": [
                {"type": "plain_text", "text": "Category: broken_tool"},
                {"type": "plain_text", "text": "Service: servicex_service"},
            ],
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "plain_text",
                    "text": "servicex_get_structure returns a 500",
                }
            ],
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Open in the portal"},
                    "url": "https://portal.example.org/triage?report=abc",
                }
            ],
        },
    ]


def test_mattermost_has_no_blocks() -> None:
    assert render_blocks("mattermost", _NOTICE) is None


def test_slack_blocks_without_a_link_or_quote_leave_those_blocks_out() -> None:
    notice = Notice(title="T", fields=(("Report", "abc"),), quote=None, link=None)

    assert [block["type"] for block in _slack_blocks(notice)] == [
        "header",
        "section",
    ]


_HOSTILE = [
    "<!channel> look",
    "<!here|here>",
    "<@U012AB3CD>",
    "<https://evil.example|click>",
    "*bold* _it_ `code` ~s~",
    "a & b > c",
    'x"}]},{"type":"section","text":{"type":"mrkdwn","text":"<!channel>"}}',
    "line one\n*Category:* forged\n> quote",
]


@pytest.mark.parametrize("hostile", _HOSTILE)
def test_slack_blocks_keep_untrusted_values_inert(hostile: str) -> None:
    """User text is plain_text, one line, with Slack's control characters escaped."""
    notice = Notice(
        title="New feedback report",
        fields=(("Category", hostile), ("Service", hostile)),
        quote=hostile,
        link="https://portal.example.org/triage/?report=abc",
    )

    blocks = _slack_blocks(notice)

    assert [block["type"] for block in blocks] == [
        "header",
        "section",
        "context",
        "actions",
    ]
    texts = _text_objects(blocks)
    assert {text["type"] for text in texts} == {"plain_text"}
    escaped = (
        " ".join(hostile.splitlines())
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    assert blocks[1]["fields"] == [
        {"type": "plain_text", "text": f"Category: {escaped}"},
        {"type": "plain_text", "text": f"Service: {escaped}"},
    ]
    assert blocks[2]["elements"] == [{"type": "plain_text", "text": escaped}]
    for text in texts:
        assert "<" not in text["text"]
        assert ">" not in text["text"]
        assert "\n" not in text["text"]
    # Built as data, not by string templating: a quote cannot close the JSON.
    assert json.loads(json.dumps(blocks)) == blocks


def test_slack_header_is_cut_to_150_characters() -> None:
    blocks = _slack_blocks(Notice(title="T" * 400, fields=(), quote=None, link=None))

    header = blocks[0]["text"]["text"]
    assert len(header) == 150
    assert header == "T" * 149 + "…"


def test_slack_quote_is_cut_to_3000_characters() -> None:
    blocks = _slack_blocks(Notice(title="T", fields=(), quote="q" * 5000, link=None))

    quote = blocks[1]["elements"][0]["text"]
    assert len(quote) == 3000
    assert quote == "q" * 2999 + "…"


def test_slack_truncation_never_splits_an_escape() -> None:
    """A cut lands between whole entities, so no '&l' fragment is left behind."""
    blocks = _slack_blocks(Notice(title="T", fields=(), quote="<" * 2000, link=None))

    quote = blocks[1]["elements"][0]["text"]
    assert len(quote) <= 3000
    assert quote.endswith("…")
    body = quote.removesuffix("…")
    assert body == "&lt;" * (len(body) // 4)


def test_slack_field_text_is_cut_to_2000_characters() -> None:
    blocks = _slack_blocks(
        Notice(title="T", fields=(("Service", "s" * 5000),), quote=None, link=None)
    )

    [field] = blocks[1]["fields"]
    assert len(field["text"]) == 2000
    assert field["text"].startswith("Service: sss")
    assert field["text"].endswith("s…")


def test_slack_fields_are_split_into_sections_of_at_most_ten() -> None:
    fields = tuple((f"L{i}", f"v{i}") for i in range(23))

    blocks = _slack_blocks(Notice(title="T", fields=fields, quote=None, link=None))

    sections = [block for block in blocks if block["type"] == "section"]
    assert [len(section["fields"]) for section in sections] == [10, 10, 3]
    assert [f["text"] for s in sections for f in s["fields"]] == [
        f"L{i}: v{i}" for i in range(23)
    ]


def test_slack_button_text_is_cut_to_75_characters() -> None:
    blocks = _slack_blocks(
        Notice(
            title="T",
            fields=(),
            quote=None,
            link="https://portal.example.org/triage/?report=abc",
            link_text="b" * 100,
        )
    )

    [button] = blocks[1]["elements"]
    assert len(button["text"]["text"]) == 75
