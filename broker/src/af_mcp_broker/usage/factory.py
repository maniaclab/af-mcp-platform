"""Builds the usage store selected by ``settings.usage_store``.

The lifespan owns the store and hands it to its consumers; the edges see only
the ``UsageStore`` contract the package exports, never a backend, so the
builder lives here rather than in the package ``__init__``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, assert_never

from af_mcp_broker.config import InMemoryUsageStoreConfig, PostgresUsageStoreConfig
from af_mcp_broker.errors import require
from af_mcp_broker.usage.otel_events import (
    EventEmittingUsageStore,
    OtelUsageEventEmitter,
)
from af_mcp_broker.usage.postgres import PostgresUsageStore
from af_mcp_broker.usage.store import InMemoryUsageStore, UsageStore

if TYPE_CHECKING:
    import asyncpg

    from af_mcp_broker.config import Settings


def build_usage_store(settings: Settings, pool: asyncpg.Pool | None) -> UsageStore:
    """Build the (not yet started) store selected by ``settings.usage_store``.

    *pool* is the process's pool to the platform database (``postgres.py``),
    opened whenever the postgres backend is selected.

    With ``settings.usage_events_otlp_enabled`` the store is wrapped so each
    recorded usage is also emitted as an OTel log record (``otel_events.py``).
    The ``match`` is exhaustive over the ``UsageStoreConfig`` union:
    ``assert_never`` makes mypy fail when a backend is added without a branch
    here.
    """
    store: UsageStore
    backend = settings.usage_store
    match backend:
        case InMemoryUsageStoreConfig():
            store = InMemoryUsageStore()
        case PostgresUsageStoreConfig():
            store = PostgresUsageStore(
                require(pool, "the postgres usage backend opens the platform pool")
            )
        case _:
            assert_never(backend)
    if settings.usage_events_otlp_enabled:
        store = EventEmittingUsageStore(store, OtelUsageEventEmitter())
    return store
