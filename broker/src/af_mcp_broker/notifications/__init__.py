"""Named notification channels (issue #587): formatting per channel type, an outbox a feature writes in its own transaction, and a worker that delivers it."""

from af_mcp_broker.notifications.formatting import Notice, render, render_blocks

__all__ = ["Notice", "render", "render_blocks"]
