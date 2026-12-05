"""Named notification channels (issue #587): formatting per channel type, an outbox a feature writes in its own transaction, and a worker that delivers it."""

from af_mcp_broker.notifications.formatting import (
    Mail,
    Notice,
    render,
    render_blocks,
    render_mail,
)

__all__ = ["Mail", "Notice", "render", "render_blocks", "render_mail"]
