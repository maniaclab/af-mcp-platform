"""Per-channel-type formatting of a notification (issue #587): trusted structure, untrusted values escaped so they cannot mention, link or restyle."""

from __future__ import annotations

import json
import re
from html import escape as html_escape
from typing import Any

import pytest

from af_mcp_broker.notifications import (
    Mail,
    Notice,
    header_line,
    render,
    render_blocks,
    render_mail,
    render_preformatted,
)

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
            "type": "section",
            "text": {
                "type": "plain_text",
                "text": "servicex_get_structure returns a 500",
            },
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
        "section",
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
    assert blocks[2]["text"] == {"type": "plain_text", "text": escaped}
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

    quote = blocks[1]["text"]["text"]
    assert len(quote) == 3000
    assert quote == "q" * 2999 + "…"


def test_slack_truncation_never_splits_an_escape() -> None:
    """A cut lands between whole entities, so no '&l' fragment is left behind."""
    blocks = _slack_blocks(Notice(title="T", fields=(), quote="<" * 2000, link=None))

    quote = blocks[1]["text"]["text"]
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


# ---------------------------------------------------------------------------
# Mailgun email: a plain text body, a subject from the broker's own text,
# and an HTML part with every value escaped
# ---------------------------------------------------------------------------


def _mail(notice: Notice) -> Mail:
    mail = render_mail("mailgun", notice)
    assert mail is not None
    return mail


def test_mailgun_text() -> None:
    assert render("mailgun", _NOTICE) == (
        "New feedback report\n"
        "\n"
        "Category: broken_tool\n"
        "Service: servicex_service\n"
        "\n"
        "> servicex_get_structure returns a 500\n"
        "\n"
        "Open in the portal: https://portal.example.org/triage?report=abc"
    )


def test_mailgun_text_without_a_link_or_quote_leaves_those_lines_out() -> None:
    notice = Notice(title="T", fields=(("Report", "abc"),), quote=None, link=None)

    assert render("mailgun", notice) == "T\n\nReport: abc"


def test_mailgun_subject_is_the_title_and_the_reference() -> None:
    notice = Notice(
        title="New feedback report",
        fields=(),
        quote="user text never reaches the subject",
        link=None,
        reference="abc-123",
    )

    assert _mail(notice).subject == "New feedback report (abc-123)"


def test_mailgun_subject_without_a_reference_is_the_title() -> None:
    assert _mail(_NOTICE).subject == "New feedback report"


@pytest.mark.parametrize(
    ("title", "reference", "expected"),
    [
        (
            "New report\r\nBcc: victim@example.org",
            None,
            "New report Bcc: victim@example.org",
        ),
        (
            "New report",
            "abc\nBcc: victim@example.org",
            "New report (abc Bcc: victim@example.org)",
        ),
        (
            "New report\rX-Injected: 1",
            "abc\r\n\r\nbody",
            "New report X-Injected: 1 (abc body)",
        ),
        (
            "New\x00report\x1b[31m\u2028Bcc: x",
            "a\tb\x0bc\x85d",
            "Newreport[31m Bcc: x (a b c d)",
        ),
    ],
)
def test_mailgun_subject_cannot_inject_a_header(
    title: str, reference: str | None, expected: str
) -> None:
    """A line break in a subject would end the header and start a forged one; every break and control character is removed."""
    subject = _mail(
        Notice(title=title, fields=(), quote=None, link=None, reference=reference)
    ).subject

    assert subject == expected
    assert all(char.isprintable() for char in subject)


def test_mailgun_html_layout() -> None:
    assert _mail(_NOTICE).html == (
        "<p><strong>New feedback report</strong></p>\n"
        "<p>Category: broken_tool<br>\n"
        "Service: servicex_service</p>\n"
        "<blockquote>servicex_get_structure returns a 500</blockquote>\n"
        '<p><a href="https://portal.example.org/triage?report=abc">'
        "Open in the portal</a></p>"
    )


def test_mailgun_html_without_a_link_or_quote_leaves_those_parts_out() -> None:
    notice = Notice(title="T", fields=(), quote=None, link=None)

    assert _mail(notice).html == "<p><strong>T</strong></p>"


_HOSTILE_HTML = [
    "<script>alert(1)</script>",
    "</blockquote><a href='https://evil.example'>click</a>",
    '"><img src=x onerror=alert(1)>',
    "a & b < c",
    "line one\nCategory: forged",
]


@pytest.mark.parametrize("hostile", _HOSTILE_HTML)
def test_mailgun_html_escapes_untrusted_values(hostile: str) -> None:
    notice = Notice(
        title="New feedback report",
        fields=(("Category", hostile),),
        quote=hostile,
        link="https://portal.example.org/triage/?report=abc",
    )

    html = _mail(notice).html

    escaped = html_escape(" ".join(hostile.splitlines()), quote=True)
    assert f"<p>Category: {escaped}</p>" in html
    assert f"<blockquote>{escaped}</blockquote>" in html
    # The only tags are the renderer's own.
    assert re.findall(r"<(/?\w+)", html) == [
        "p",
        "strong",
        "/strong",
        "/p",
        "p",
        "/p",
        "blockquote",
        "/blockquote",
        "p",
        "a",
        "/a",
        "/p",
    ]


@pytest.mark.parametrize("hostile", _HOSTILE_HTML)
def test_mailgun_text_keeps_untrusted_values_on_one_line(hostile: str) -> None:
    """Plain text needs no markup escaping, but a value cannot forge another line."""
    notice = Notice(
        title="T", fields=(("Category", hostile),), quote=hostile, link=None
    )

    text = render("mailgun", notice)

    one_line = " ".join(hostile.splitlines())
    assert text == f"T\n\nCategory: {one_line}\n\n> {one_line}"


def test_mailgun_has_no_blocks_and_chat_types_have_no_mail() -> None:
    assert render_blocks("mailgun", _NOTICE) is None
    assert render_mail("slack", _NOTICE) is None
    assert render_mail("mattermost", _NOTICE) is None


# A preformatted message (the daily report) as each chat type posts it: one
# code block, so its layout survives and its values cannot format, link or
# mention; a backtick run could close the block early, so backticks become
# quotes.
_PREFORMATTED = "GATEWAY\nversion: 1.2.3\nuser: <!channel> & @here ```x```"


def test_slack_preformatted_text_is_one_escaped_code_block() -> None:
    assert render_preformatted("slack", _PREFORMATTED) == (
        "```\nGATEWAY\nversion: 1.2.3\nuser: &lt;!channel&gt; &amp; @here '''x'''\n```"
    )


def test_mattermost_preformatted_text_is_one_code_block_without_mentions() -> None:
    assert render_preformatted("mattermost", _PREFORMATTED) == (
        "```\nGATEWAY\nversion: 1.2.3\nuser: <!channel> & @\u200bhere '''x'''\n```"
    )


def test_mailgun_preformatted_text_is_the_plain_text() -> None:
    assert render_preformatted("mailgun", _PREFORMATTED) == _PREFORMATTED


def test_header_line_removes_line_breaks_and_control_characters() -> None:
    assert header_line("Daily\r\nBcc: x@example.org\x00 (2026-12-06)") == (
        "Daily Bcc: x@example.org (2026-12-06)"
    )
