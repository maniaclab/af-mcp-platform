"""Per-channel-type formatting of a notification (issue #587): trusted structure, untrusted values escaped so they cannot mention, link or restyle."""

from __future__ import annotations

import pytest

from af_mcp_broker.notifications import Notice, render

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
