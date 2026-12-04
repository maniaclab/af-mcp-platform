"""Named notification channels (issue #587): formatting per channel type, an outbox a feature writes in its own transaction, and a worker that delivers it."""

from af_mcp_broker.notifications.formatting import Notice, render

__all__ = ["Notice", "render"]
