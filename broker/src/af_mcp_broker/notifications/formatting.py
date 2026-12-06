"""Render a notification for one channel type (issue #587).

A ``Notice`` keeps the broker's own text (title, labels, link) apart from
values a user wrote (field values, the quote). Only the latter are escaped,
so a report's summary cannot mention a channel, add a link, or forge another
line in the operators' chat. Slack's mrkdwn and Mattermost's Markdown differ
in bold, links and mentions, so each type has its own renderer of the
webhook body's ``text``.

Slack also gets Block Kit ``blocks`` (``render_blocks``), which it shows in
place of ``text``; ``text`` stays as the fallback Slack uses for
notifications. Every value in the blocks is a ``plain_text`` object, which
Slack does not read as mrkdwn, and is still escaped and cut to Slack's
length limits.

A ``mailgun`` channel's ``text`` is a plain text mail body, which needs no
markup escaping; each value stays on one line so that it cannot forge
another line. ``render_mail`` adds the subject and an HTML part. The
subject is built only from the broker's title and reference, with every
line break and control character removed, because a line break in a
header ends it and starts a forged one (``Bcc:``). In the HTML part every
value, the broker's included, is HTML-escaped.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from html import escape as html_escape
from typing import TYPE_CHECKING, Any, assert_never

if TYPE_CHECKING:
    from af_mcp_broker.config import NotificationChannelType as ChannelType

# One Block Kit block, as JSON-ready data.
Block = dict[str, Any]

# CommonMark's backslash-escapable punctuation that can start formatting, a
# link or a mention in Mattermost.
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|~<>])")
# A mention is "@" directly followed by a name; a zero-width space between
# them keeps the text readable and the mention inert.
_ZERO_WIDTH_SPACE = "\u200b"
# Slack's three control characters in text objects: "<" opens a link or a
# mention, "&" an entity.
# https://docs.slack.dev/messaging/formatting-message-text
_SLACK_ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;"}
# Block Kit length limits, in characters, from Slack's reference pages under
# https://docs.slack.dev/reference/block-kit/ for the header block, the
# section block (at most 10 fields), the text object and the button element.
_SLACK_HEADER_CHARS = 150
_SLACK_FIELD_CHARS = 2000
_SLACK_FIELDS_PER_SECTION = 10
_SLACK_TEXT_CHARS = 3000
_SLACK_BUTTON_CHARS = 75
_ELLIPSIS = "\u2026"


@dataclass(frozen=True)
class Notice:
    """One notification: *title*, labels, *link* and *reference* are the broker's; field values and *quote* are untrusted.

    *reference* is the broker's id of what the notice is about (a report id),
    which a mail subject carries after the title.
    """

    title: str
    fields: tuple[tuple[str, str], ...]
    quote: str | None
    link: str | None
    link_text: str = "Open"
    reference: str | None = None


@dataclass(frozen=True)
class Mail:
    """The parts of a mail that ``render`` does not give: the *subject* header and the *html* body."""

    subject: str
    html: str


def _one_line(value: str) -> str:
    return " ".join(value.splitlines())


def _header_text(value: str) -> str:
    """Return *value* as one header line: whitespace runs, line breaks included, become one space, and other control and format characters are dropped."""
    return "".join(
        char
        for char in " ".join(value.split())
        if not unicodedata.category(char).startswith("C")
    )


def _slack_escape(value: str) -> str:
    return "".join(_SLACK_ENTITIES.get(char, char) for char in _one_line(value))


def _slack_fit(value: str, limit: int) -> str:
    """Return *value* escaped and at most *limit* characters long.

    A cut ends in an ellipsis and falls between whole escapes, never inside
    one, so no "&l" fragment is left for Slack to misread.
    """
    escaped = _slack_escape(value)
    if len(escaped) <= limit:
        return escaped
    kept: list[str] = []
    length = 0
    for char in _one_line(value):
        piece = _SLACK_ENTITIES.get(char, char)
        if length + len(piece) > limit - len(_ELLIPSIS):
            break
        kept.append(piece)
        length += len(piece)
    return "".join(kept) + _ELLIPSIS


def _plain_text(text: str) -> Block:
    return {"type": "plain_text", "text": text}


def _mattermost_escape(value: str) -> str:
    escaped = _MARKDOWN_SPECIAL.sub(r"\\\1", _one_line(value))
    return escaped.replace("@", "@" + _ZERO_WIDTH_SPACE)


def _render_slack(notice: Notice) -> list[str]:
    lines = [f"*{notice.title}*"]
    lines += [f"*{label}:* {_slack_escape(value)}" for label, value in notice.fields]
    if notice.quote is not None:
        lines.append(f"> {_slack_escape(notice.quote)}")
    if notice.link is not None:
        lines.append(f"<{notice.link}|{notice.link_text}>")
    return lines


def _render_mattermost(notice: Notice) -> list[str]:
    lines = [f"**{notice.title}**"]
    lines += [
        f"**{label}:** {_mattermost_escape(value)}" for label, value in notice.fields
    ]
    if notice.quote is not None:
        lines.append(f"> {_mattermost_escape(notice.quote)}")
    if notice.link is not None:
        lines.append(f"[{notice.link_text}]({notice.link})")
    return lines


def _render_mail_text(notice: Notice) -> list[str]:
    lines = [notice.title]
    if notice.fields:
        lines.append("")
        lines += [f"{label}: {_one_line(value)}" for label, value in notice.fields]
    if notice.quote is not None:
        lines += ["", f"> {_one_line(notice.quote)}"]
    if notice.link is not None:
        lines += ["", f"{notice.link_text}: {notice.link}"]
    return lines


def _mail(notice: Notice) -> Mail:
    subject = notice.title
    if notice.reference is not None:
        subject += f" ({notice.reference})"
    parts = [f"<p><strong>{html_escape(notice.title)}</strong></p>"]
    if notice.fields:
        rows = [
            f"{html_escape(label)}: {html_escape(_one_line(value))}"
            for label, value in notice.fields
        ]
        parts.append("<p>" + "<br>\n".join(rows) + "</p>")
    if notice.quote is not None:
        parts.append(f"<blockquote>{html_escape(_one_line(notice.quote))}</blockquote>")
    if notice.link is not None:
        parts.append(
            f'<p><a href="{html_escape(notice.link)}">'
            f"{html_escape(notice.link_text)}</a></p>"
        )
    return Mail(subject=_header_text(subject), html="\n".join(parts))


def _slack_blocks(notice: Notice) -> list[Block]:
    blocks: list[Block] = [
        {
            "type": "header",
            "text": _plain_text(_slack_fit(notice.title, _SLACK_HEADER_CHARS)),
        }
    ]
    fields = [
        # The label is the broker's; only the value's room shrinks.
        _plain_text(
            f"{label}: "
            + _slack_fit(value, _SLACK_FIELD_CHARS - len(label) - len(": "))
        )
        for label, value in notice.fields
    ]
    blocks.extend(
        {"type": "section", "fields": fields[start : start + _SLACK_FIELDS_PER_SECTION]}
        for start in range(0, len(fields), _SLACK_FIELDS_PER_SECTION)
    )
    if notice.quote is not None:
        # A section, not a context block: context text renders small and grey,
        # and the summary is what a reader needs first.
        blocks.append(
            {
                "type": "section",
                "text": _plain_text(_slack_fit(notice.quote, _SLACK_TEXT_CHARS)),
            }
        )
    if notice.link is not None:
        # A link button: Slack opens the URL itself; the broker handles no
        # interaction.
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": _plain_text(
                            _slack_fit(notice.link_text, _SLACK_BUTTON_CHARS)
                        ),
                        "url": notice.link,
                    }
                ],
            }
        )
    return blocks


def render_blocks(channel_type: ChannelType, notice: Notice) -> list[Block] | None:
    """Return *notice* as Block Kit blocks for a channel of *channel_type*, or None when the type has no blocks."""
    if channel_type == "slack":
        return _slack_blocks(notice)
    if channel_type == "mattermost" or channel_type == "mailgun":  # noqa: PLR1714 -- mypy narrows == chains, not `in`
        return None
    assert_never(channel_type)


def render_mail(channel_type: ChannelType, notice: Notice) -> Mail | None:
    """Return the subject and HTML part of *notice* for a channel of *channel_type*, or None when the type does not send mail."""
    if channel_type == "mailgun":
        return _mail(notice)
    if channel_type == "slack" or channel_type == "mattermost":  # noqa: PLR1714 -- mypy narrows == chains, not `in`
        return None
    assert_never(channel_type)


def header_line(value: str) -> str:
    """Return *value* as one mail header line, as a ``Notice``'s subject is built: line breaks become spaces and control characters are dropped."""
    return _header_text(value)


def render_preformatted(channel_type: ChannelType, text: str) -> str:
    """Return the broker's preformatted *text*, which can carry untrusted values, as the message text for a channel of *channel_type*.

    A chat type gets one code block, which keeps the text's layout and is not
    read as markup; backticks become quotes so that no value can close the
    block. Slack still reads its control characters inside a code block, so
    they are escaped, and a Mattermost mention gets a zero-width space. A
    mail's plain text body is *text* unchanged.
    """
    if channel_type == "mailgun":
        return text
    fenced = text.replace("`", "'")
    if channel_type == "slack":
        body = "".join(_SLACK_ENTITIES.get(char, char) for char in fenced)
    elif channel_type == "mattermost":
        body = fenced.replace("@", "@" + _ZERO_WIDTH_SPACE)
    else:
        assert_never(channel_type)
    return f"```\n{body}\n```"


def render(channel_type: ChannelType, notice: Notice) -> str:
    """Return *notice* as the message text for a channel of *channel_type*: a chat message, or a mail's plain text body."""
    if channel_type == "slack":
        return "\n".join(_render_slack(notice))
    if channel_type == "mattermost":
        return "\n".join(_render_mattermost(notice))
    if channel_type == "mailgun":
        return "\n".join(_render_mail_text(notice))
    assert_never(channel_type)
