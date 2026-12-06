"""Named notification channels (issue #587): formatting per channel type, an outbox a feature writes in its own transaction, and a worker that delivers it."""

from af_mcp_broker.notifications.formatting import (
    Mail,
    Notice,
    header_line,
    render,
    render_blocks,
    render_mail,
    render_preformatted,
)

__all__ = [
    "Mail",
    "Notice",
    "header_line",
    "render",
    "render_blocks",
    "render_mail",
    "render_preformatted",
]
