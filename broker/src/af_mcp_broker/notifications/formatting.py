"""Render a notification for one channel type (issue #587).

A ``Notice`` keeps the broker's own text (title, labels, link) apart from
values a user wrote (field values, the quote). Only the latter are escaped,
so a report's summary cannot mention a channel, add a link, or forge another
line in the operators' chat. Slack's mrkdwn and Mattermost's Markdown differ
in bold, links and mentions, so each type has its own renderer; both are
plain text in a ``{"text": ...}`` webhook body.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, assert_never

if TYPE_CHECKING:
    from af_mcp_broker.config import NotificationChannelType as ChannelType

# CommonMark's backslash-escapable punctuation that can start formatting, a
# link or a mention in Mattermost.
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|~<>])")
# A mention is "@" directly followed by a name; a zero-width space between
# them keeps the text readable and the mention inert.
_ZERO_WIDTH_SPACE = "\u200b"


@dataclass(frozen=True)
class Notice:
    """One notification: *title*, labels and *link* are the broker's; field values and *quote* are untrusted."""

    title: str
    fields: tuple[tuple[str, str], ...]
    quote: str | None
    link: str | None
    link_text: str = "Open"


def _one_line(value: str) -> str:
    return " ".join(value.splitlines())


def _slack_escape(value: str) -> str:
    # Slack's three control characters: "<" opens a link or a mention.
    return (
        _one_line(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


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


def render(channel_type: ChannelType, notice: Notice) -> str:
    """Return *notice* as the message text for a channel of *channel_type*."""
    if channel_type == "slack":
        return "\n".join(_render_slack(notice))
    if channel_type == "mattermost":
        return "\n".join(_render_mattermost(notice))
    assert_never(channel_type)
